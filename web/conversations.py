"""One conversation's page, built from the same `Conversation` as the `!aisession` paste, and its live updates.

The page is drawn by `web/convo_render.py` from the conversation `render_single()`
(the `!aisession` paste) is made from, so it never shows more than the paste:
same lines, same redaction, same tool descriptions. Live updates come from one `ConversationWatcher` per conversation
that someone is watching, however many viewers it has. It checks the
conversation's files every second (a `stat` each), re-parses only files that
changed, and sends each viewer what changed: the heading, the lines from the
first one that differs, and the live status from the bot's `ai.jobs` snapshot.

A finished conversation stays followed while the bot can still resume it (its
follow-up window, from the snapshot's `resumable`): a follow-up's turn is a new
file of the same thread, so it streams into the same page.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from bot.ai_help.chat_transcript import (
    Conversation,
    LiveJob,
    LiveRequester,
    LiveState,
    SessionFile,
    build_conversations,
    job_status,
    parse_session_file,
    single_title,
    span_text,
)
from web import convo_render
from web.convo_render import Linker
from web.index import TranscriptIndex
from web.push import PushStore

logger = logging.getLogger(__name__)

POLL_INTERVAL_S = 1.0
KEEPALIVE_S = 30.0
PARSE_CACHE_SIZE = 512
RENDER_CACHE_SIZE = 256
# A watcher with no viewers left stops after this long.
IDLE_STOP_S = 10.0
SUBSCRIBER_QUEUE = 64


class ParseCache:
    """Parsed transcript files by (mtime, size), LRU. Thread-safe."""

    def __init__(self, size: int = PARSE_CACHE_SIZE):
        self._size = size
        self._lock = threading.Lock()
        self._items: OrderedDict[str, tuple[tuple[int, int], SessionFile | None]] = OrderedDict()

    def stamp(self, path: str) -> tuple[int, int] | None:
        try:
            st = Path(path).stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def get(self, path: str) -> SessionFile | None:
        stamp = self.stamp(path)
        if stamp is None:
            return None
        with self._lock:
            hit = self._items.get(path)
            if hit is not None and hit[0] == stamp:
                self._items.move_to_end(path)
                return hit[1]
        parsed = parse_session_file(Path(path), steps=True)
        with self._lock:
            self._items[path] = (stamp, parsed)
            while len(self._items) > self._size:
                self._items.popitem(last=False)
        return parsed


@dataclass
class LiveInfo:
    """What the bot says about a conversation right now."""

    known: bool  # The bot is connected and has sent its state
    jobs: list[dict[str, Any]] = field(default_factory=list)
    ask_session_ids: set[str] = field(default_factory=set)
    follow_until: float | None = None  # When the thread's follow-up window closes, if it can be resumed


def live_info(store: PushStore, thread_id: str, index: TranscriptIndex) -> LiveInfo:
    payload = store.get("ai.jobs", "all")
    if not isinstance(payload, dict):
        return LiveInfo(known=False)
    info = LiveInfo(known=True)
    for ask in payload.get("asks") or ():
        if isinstance(ask, dict) and ask.get("thread_id") == thread_id:
            info.ask_session_ids.add(str(ask.get("session_id")))
    resumable = payload.get("resumable")
    if isinstance(resumable, dict) and isinstance(resumable.get(thread_id), (int, float)):
        info.follow_until = float(resumable[thread_id])
    for job in payload.get("jobs") or ():
        if not isinstance(job, dict):
            continue
        threads = set(job.get("thread_ids") or ())
        threads |= {t for p in job.get("parent_session_ids") or () if (t := index.thread_of_session(str(p)))}
        if thread_id in threads:
            info.jobs.append(job)
    return info


def _live_state(info: LiveInfo, files: list[SessionFile]) -> LiveState:
    if not info.known:
        # Unknown: a turn without a footer may still be running, so don't call it stopped.
        return LiveState(ask_session_ids=frozenset(f.session_id for f in files if f.finished is None))
    jobs = []
    for job in info.jobs:
        parents = tuple(str(p) for p in job.get("parent_session_ids") or ())
        jobs.append(LiveJob(
            session_id=str(job.get("session_id") or ""),
            mode=str(job.get("mode") or "research"),
            label="",
            position=int(job.get("position") or 0),
            enqueued_at=float(job.get("enqueued_at") or 0.0),
            started_at=float(job["started_at"]) if job.get("started_at") is not None else None,
            requesters=tuple(LiveRequester("", "", None, "", p) for p in parents),
        ))
    return LiveState(ask_session_ids=frozenset(info.ask_session_ids), jobs=tuple(jobs))


def _job_from_payload(job: dict[str, Any]) -> LiveJob:
    return LiveJob(
        session_id="", mode=str(job.get("mode") or "research"), label="",
        position=int(job.get("position") or 0), enqueued_at=float(job.get("enqueued_at") or 0.0),
        started_at=float(job["started_at"]) if job.get("started_at") is not None else None,
    )


@dataclass
class View:
    """A rendered conversation: what the page and the live updates are made of."""

    title: str
    heading: str  # HTML of the conversation heading
    lines: list[str]  # HTML of each line
    status: str  # Plain text: running time and queue positions, the follow-up window, or ""
    live: bool  # Still running or queued
    known: bool  # Whether the bot's live state is known
    found: bool  # False when there's nothing on disk or queued for this id
    finished_stamp: tuple | None = None
    waiting: bool = False  # Finished, but a follow-up can still continue it: keep following

    @property
    def following(self) -> bool:
        """Whether the page keeps listening for changes."""
        return self.live or self.waiting

    def body_html(self) -> str:
        items = "\n".join(self.lines)
        return (f'<h3 class="conv-head" id="conv-heading">{self.heading}</h3>\n'
                f'<ol class="chat" id="conv-lines">\n{items}\n</ol>')


def _status_text(conv: Conversation | None, info: LiveInfo, now: float, *, waiting: bool = False) -> str:
    if not info.known:
        return "live status unknown (the bot isn't connected)"
    if waiting and info.follow_until is not None:
        return f"finished · follow-ups will appear here for another {span_text(info.follow_until - now)}"
    parts: list[str] = []
    if conv is not None and conv.running:
        parts.append(f"running {span_text(now - conv.turn_started)}")
    for job in info.jobs:
        parts.append(job_status(_job_from_payload(job), now, None))
    return ", ".join(parts)


def build_view(thread_id: str, index: TranscriptIndex, cache: ParseCache, store: PushStore,
               *, now: float | None = None, linker: Linker | None = None) -> View:
    """Reads and renders one conversation (blocking: run it off the event loop)."""
    now = time.time() if now is None else now
    linker = linker or Linker()
    paths = index.files_for(thread_id)
    files = [f for f in (cache.get(p) for p in paths) if f is not None]
    info = live_info(store, thread_id, index)
    convs = build_conversations(files, _live_state(info, files)) if files else []
    conv = next((c for c in convs if c.key == thread_id), None)
    if conv is None:
        if info.known and info.jobs:
            # Queued, with no transcript yet (`!aiaudit` waiting in line).
            return View(
                title="!ask conversation (queued)", heading="Waiting in line", lines=[],
                status=_status_text(None, info, now), live=True, known=True, found=True,
            )
        return View(title="", heading="", lines=[], status="", live=False, known=info.known, found=False)
    title = single_title(conv)
    heading = convo_render.heading_html(conv, now)
    lines = convo_render.lines_html(conv, linker)
    unfinished = any(f.finished is None for f in files)
    # An open turn the bot names counts even before its file is indexed (a follow-up just started).
    live = conv.running or bool(info.ask_session_ids) or bool(info.jobs) or (not info.known and unfinished)
    waiting = not live and info.follow_until is not None and info.follow_until > now
    # Only a conversation the bot says is over (and can't be resumed) is cached as final.
    final = not live and not waiting and info.known
    stamp = tuple((p, cache.stamp(p)) for p in paths) if final else None
    status = _status_text(conv, info, now, waiting=waiting) if live or waiting else ""
    return View(
        title=title, heading=heading, lines=lines, status=status,
        live=live, known=info.known, found=True, finished_stamp=stamp, waiting=waiting,
    )


class RenderCache:
    """Views of finished conversations, valid while their files are unchanged."""

    def __init__(self, size: int = RENDER_CACHE_SIZE):
        self._size = size
        self._items: OrderedDict[str, View] = OrderedDict()

    def get(self, thread_id: str, index: TranscriptIndex, cache: ParseCache) -> View | None:
        view = self._items.get(thread_id)
        if view is None or view.finished_stamp is None:
            return None
        paths = index.files_for(thread_id)
        current = tuple((p, cache.stamp(p)) for p in paths)
        if current != view.finished_stamp:
            self._items.pop(thread_id, None)
            return None
        self._items.move_to_end(thread_id)
        return view

    def put(self, thread_id: str, view: View) -> None:
        if view.finished_stamp is None:
            self._items.pop(thread_id, None)
            return
        self._items[thread_id] = view
        while len(self._items) > self._size:
            self._items.popitem(last=False)


Event = tuple[str, dict[str, Any]]


def state_event(view: View) -> Event:
    return "state", {
        "title": view.title, "heading": view.heading, "lines": view.lines,
        "status": view.status, "live": view.live, "known": view.known, "waiting": view.waiting,
    }


def diff_events(old: View, new: View) -> list[Event]:
    out: list[Event] = []
    if new.heading != old.heading or new.title != old.title:
        out.append(("heading", {"title": new.title, "heading": new.heading}))
    first = 0
    while first < min(len(old.lines), len(new.lines)) and old.lines[first] == new.lines[first]:
        first += 1
    if first < len(old.lines) or first < len(new.lines):
        out.append(("lines", {"from": first, "html": new.lines[first:]}))
    if (new.status, new.live, new.known, new.waiting) != (old.status, old.live, old.known, old.waiting):
        out.append(("status", {"status": new.status, "live": new.live, "known": new.known, "waiting": new.waiting}))
    return out


class ConversationWatcher:
    """Follows one conversation for all its viewers."""

    def __init__(self, thread_id: str, hub: "WatcherHub"):
        self.thread_id = thread_id
        self.hub = hub
        self.subscribers: set[asyncio.Queue[Event | None]] = set()
        self.view: View | None = None
        self._stamps: tuple | None = None
        self._wake = asyncio.Event()
        self._ready = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.done = False

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"watch-{self.thread_id}")

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()

    def poke(self) -> None:
        self._wake.set()

    def _broadcast(self, events: list[Event | None]) -> None:
        for q in list(self.subscribers):
            for event in events:
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    # A viewer that can't keep up starts over from a fresh state.
                    self.subscribers.discard(q)
                    try:
                        while True:
                            q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                    q.put_nowait(None)
                    break

    def _file_stamps(self) -> tuple:
        paths = self.hub.index.files_for(self.thread_id)
        return tuple((p, self.hub.parse_cache.stamp(p)) for p in paths)

    async def _rebuild(self) -> None:
        new = await asyncio.to_thread(
            build_view, self.thread_id, self.hub.index, self.hub.parse_cache, self.hub.store,
            linker=self.hub.linker,
        )
        old, self.view = self.view, new
        if old is not None:
            events = diff_events(old, new)
            if events:
                self._broadcast(events)
        if not new.following:
            self.done = True
            self._broadcast([("done", {}), None])

    async def _run(self) -> None:
        try:
            idle_since: float | None = None
            last_status = 0.0
            while not self.done:
                stamps = await asyncio.to_thread(self._file_stamps)
                now = time.monotonic()
                # The heading's running time and the status tick on their own every few seconds.
                if stamps != self._stamps or self._wake.is_set() or now - last_status >= 5:
                    self._wake.clear()
                    self._stamps = stamps
                    last_status = now
                    await self._rebuild()
                    self._ready.set()
                if not self.subscribers:
                    idle_since = idle_since or now
                    if now - idle_since >= IDLE_STOP_S:
                        break
                else:
                    idle_since = None
                try:
                    await asyncio.wait_for(self._wake.wait(), POLL_INTERVAL_S)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Watcher for a conversation failed")
            self._broadcast([None])
        finally:
            self.done = True
            self._ready.set()
            self.hub._forget(self)

    async def subscribe(self) -> tuple[asyncio.Queue[Event | None], View | None]:
        """A queue of events for one viewer, and the view to start from (None if the watcher failed)."""
        await self._ready.wait()
        q: asyncio.Queue[Event | None] = asyncio.Queue(SUBSCRIBER_QUEUE)
        if not self.done:
            self.subscribers.add(q)
        return q, self.view

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)


class WatcherHub:
    """The watchers of every conversation someone is following."""

    def __init__(self, index: TranscriptIndex, store: PushStore, parse_cache: ParseCache | None = None):
        self.index = index
        self.store = store
        self.parse_cache = parse_cache or ParseCache()
        self.linker = Linker()
        self.watchers: dict[str, ConversationWatcher] = {}
        self._unsubscribe: Callable[[], None] | None = None

    def start(self) -> None:
        self._unsubscribe = self.store.subscribe(self._on_push)

    def stop(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
        for w in list(self.watchers.values()):
            w.stop()

    def _on_push(self, topic: str) -> None:
        if topic in ("ai.jobs", "*"):
            for w in self.watchers.values():
                w.poke()

    def poke_all(self) -> None:
        """New files were indexed: a watched conversation may have grown a file."""
        for w in self.watchers.values():
            w.poke()

    def watcher(self, thread_id: str) -> ConversationWatcher:
        w = self.watchers.get(thread_id)
        if w is None or w.done:
            w = ConversationWatcher(thread_id, self)
            self.watchers[thread_id] = w
            w.start()
        return w

    def _forget(self, w: ConversationWatcher) -> None:
        if self.watchers.get(w.thread_id) is w:
            del self.watchers[w.thread_id]
