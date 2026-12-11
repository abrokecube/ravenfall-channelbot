"""The `!aisessions` pages: `/h/<id>`, the conversations a saved filter picks, kept live.

The bot saves the filter (`bot/ai_help/history_pages.py`): whose conversations
(one user's or everyone's), from when, and an optional search. The page is built
here from the transcripts on disk, like `/s/<thread_id>`, and each conversation
on it is drawn exactly like its own page (`web/convo_render.py`), so the page
never shows more than the `!aisession` pastes of the conversations it lists.

For `LIVE_S` after the command a `HistoryWatcher` follows it for all its viewers:
new conversations, new lines and the bot's live state (`ai.jobs`) show up as
they happen. Only the cards that changed are sent. After that the page stays as
it was, and stops following.
"""

from __future__ import annotations

import asyncio
import html
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

from bot.ai_help.chat_transcript import (
    Conversation,
    LiveJob,
    LiveRequester,
    LiveState,
    Scope,
    SessionFile,
    build_conversations,
    matches_search,
)
from bot.ai_help.history_pages import HistoryQuery
from web import convo_render
from web.conversations import ConversationWatcher, Event, ParseCache, WatcherHub
from web.convo_render import Linker
from web.index import TranscriptIndex
from web.pages import page as _page
from web.push import PushStore

# Conversations listed at most; the oldest beyond this are left out.
MAX_CARDS = 300


@dataclass
class HistoryView:
    """A rendered `!aisessions` page."""

    title: str
    summary: str  # Plain text: how many, since when, the search
    items: list[tuple[str, str]]  # (key, HTML): day headings and conversation cards, newest first
    status: str  # Plain text
    following: bool
    known: bool
    running: int = 0
    left_out: int = 0
    paths: tuple[str, ...] = field(default_factory=tuple)

    def body_html(self) -> str:
        return "\n".join(f'<div class="h-item" data-key="{html.escape(k)}">{v}</div>' for k, v in self.items)


def live_state_all(store: PushStore, files: list[SessionFile]) -> tuple[bool, LiveState]:
    """Every open turn and job the bot names, as a `LiveState`, and whether the bot's state is known."""
    payload = store.get("ai.jobs", "all")
    if not isinstance(payload, dict):
        return False, LiveState(ask_session_ids=frozenset(f.session_id for f in files if f.finished is None))
    asks = frozenset(
        str(a.get("session_id")) for a in payload.get("asks") or () if isinstance(a, dict) and a.get("session_id")
    )
    jobs = []
    for job in payload.get("jobs") or ():
        if not isinstance(job, dict):
            continue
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
    return True, LiveState(ask_session_ids=asks, jobs=tuple(jobs))


def candidate_paths(query: HistoryQuery, index: TranscriptIndex) -> tuple[str, ...]:
    """Every transcript file of a conversation with a file from the filter's start day on."""
    day = datetime.fromtimestamp(query.start, UTC).strftime("%Y-%m-%d")
    paths: set[str] = set()
    for thread in index.threads_since(day):
        paths.update(index.files_for(thread))
    return tuple(sorted(paths))


def whose(query: HistoryQuery) -> str:
    return "Everyone's" if query.everyone else f"{query.login or 'Someone'}'s"


def select_conversations(convs: list[Conversation], query: HistoryQuery, end: float) -> list[Conversation]:
    scope = Scope(user_id=query.user_id, login=query.login)
    return [
        c for c in convs
        if scope.matches(c) and (c.running or c.last >= query.start) and c.start <= end
        and matches_search(c, query.search)
    ]


def build_history(query: HistoryQuery, index: TranscriptIndex, cache: ParseCache, store: PushStore,
                  *, linker: Linker | None = None, now: float | None = None) -> HistoryView:
    """Reads and renders a filter's conversations (blocking: run it off the event loop)."""
    now = time.time() if now is None else now
    linker = linker or Linker()
    paths = candidate_paths(query, index)
    files = [f for f in (cache.get(p) for p in paths) if f is not None]
    known, live = live_state_all(store, files)
    end = min(now, query.live_until)
    chosen = select_conversations(build_conversations(files, live), query, end)
    left_out = max(0, len(chosen) - MAX_CARDS)
    chosen = chosen[:MAX_CARDS]
    following = now < query.live_until
    running = sum(1 for c in chosen if c.running)
    start = convo_render.time_html(query.start, fmt="day")
    n = len(chosen) + left_out
    summary = f"{n} conversation{'s' if n != 1 else ''} since {start}"
    if query.search:
        summary += f' with "{html.escape(query.search)}"'
    if following:
        status = f"{running} running" if running else "Watching for new conversations"
        if not known:
            status = "Live status unavailable (bot is offline)"
    else:
        status = ""
    return HistoryView(
        title=f"{whose(query)} !ask conversations",
        summary=summary,
        items=convo_render.grouped(chosen, now, linker),
        status=status,
        following=following,
        known=known,
        running=running,
        left_out=left_out,
        paths=paths,
    )


def state_event(view: HistoryView) -> Event:
    return "state", {
        "order": [k for k, _ in view.items], "html": dict(view.items), "summary": view.summary,
        "status": view.status, "live": view.following, "known": view.known, "running": view.running,
    }


def diff_events(old: HistoryView, new: HistoryView) -> list[Event]:
    out: list[Event] = []
    before = dict(old.items)
    order = [k for k, _ in new.items]
    changed = {k: v for k, v in new.items if before.get(k) != v}
    if changed or order != [k for k, _ in old.items]:
        out.append(("items", {"order": order, "html": changed}))
    if (new.summary, new.status, new.following, new.known, new.running) != \
            (old.summary, old.status, old.following, old.known, old.running):
        out.append(("status", {"summary": new.summary, "status": new.status, "live": new.following,
                               "known": new.known, "running": new.running}))
    return out


class HistoryWatcher(ConversationWatcher):
    """Follows one `!aisessions` page for all its viewers, the way `ConversationWatcher` follows a conversation."""

    def __init__(self, query: HistoryQuery, hub: WatcherHub, linker: Linker):
        super().__init__(f"h:{query.id}", hub)
        self.query = query
        self.linker = linker
        self.view: HistoryView | None = None  # type: ignore[assignment]

    def _file_stamps(self) -> tuple:
        paths = candidate_paths(self.query, self.hub.index)
        return tuple((p, self.hub.parse_cache.stamp(p)) for p in paths)

    async def _rebuild(self) -> None:
        new = await asyncio.to_thread(
            build_history, self.query, self.hub.index, self.hub.parse_cache, self.hub.store, linker=self.linker,
        )
        old, self.view = self.view, new
        if old is not None:
            events = diff_events(old, new)
            if events:
                self._broadcast(events)
        if not new.following:
            self.done = True
            self._broadcast([("done", {}), None])


def history_watcher(hub: WatcherHub, query: HistoryQuery, linker: Linker) -> HistoryWatcher:
    """The page's watcher, started if none is running."""
    key = f"h:{query.id}"
    w = hub.watchers.get(key)
    if not isinstance(w, HistoryWatcher) or w.done:
        w = HistoryWatcher(query, hub, linker)
        hub.watchers[key] = w
        w.start()
    return w


def history_page(page_id: str, view: HistoryView) -> str:
    """The `/h/<id>` page."""
    state = "live" if view.following and view.known else ("unknown" if view.following else "finished")
    badge = {"live": "[live]", "unknown": "[live?]", "finished": "[snapshot]"}[state]
    status = html.escape(view.status)
    more = (f'<p class="muted">{view.left_out} older conversation{"s" if view.left_out != 1 else ""} '
            "omitted. Narrow the list with <code>--since</code>, <code>@user</code>, or <code>--search</code>.</p>") if view.left_out else ""
    empty = "" if view.items else '<p class="muted" id="h-empty">No conversations yet.</p>'
    body = f"""    <main class="markdown-content history" id="history"
        data-events="/h/{page_id}/events" data-live="{'1' if view.following else '0'}">
        <h1 id="conv-title">{html.escape(view.title)}</h1>
        <p class="h-summary" id="h-summary">{view.summary}</p>
        <p class="live-status" id="live-status" data-state="{state}"{'' if status else ' hidden'}>{status}</p>
        <div class="filters" id="filters" hidden>
            <label>user <select id="f-user"><option value="">everyone</option></select></label>
            <label>channel <select id="f-channel"><option value="">all</option></select></label>
            <label>find <input id="f-text" type="search" placeholder="search" autocomplete="off"></label>
            <label class="check"><input id="f-tools" type="checkbox"> hide bot steps</label>
        </div>
        {empty}
        <div id="h-items">
{view.body_html()}
        </div>
        {more}
        <p class="muted page-note" id="time-note">Times shown in UTC.</p>
    </main>"""
    title = html.escape(view.title)
    top_left = f'<span class="item-title" id="bar-title" title="{title}">{title}</span>'
    top_right = f'<span class="info live-badge" id="live-badge" data-state="{state}">{badge}</span>'
    return _page(view.title, body, top_left=top_left, top_right=top_right,
                 scripts=("conv.js", "socket.js", "history.js"))


def history_not_found_page() -> str:
    body = """    <main class="simple-page">
        <h1>Conversation list not found</h1>
        <p>No conversation list exists at this URL. Lists expire after 7 days,
        or the link may be mistyped. Run <code>!aisessions</code> again to create a new one.</p>
    </main>"""
    return _page("Conversation list not found", body, top_left="<span>404</span>",
                 top_right='<a href="/" class="button">[home]</a>')
