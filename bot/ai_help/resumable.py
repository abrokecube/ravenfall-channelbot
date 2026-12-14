"""Saved `!ask` threads a chatter can follow up on.

After a turn that answered, the service saves the orchestrator's whole
conversation (the exact messages, so a resumed turn reuses the KV prompt cache),
the shared draft document, the `data` children with their conversations, and the
context tracker's counters. The chatter's next `!ask` within the follow-up window
(`AI_HELP_FOLLOWUP_WINDOW_SECONDS` after the latest reply) can resume the thread
instead of starting over.

Threads live in memory and in `<transcripts_dir>/resumable/<thread_id>.json`, so
they survive a restart. Expired or unreadable files are deleted when the store
loads, and expired threads are dropped whenever they are looked up.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Callable

from bot.ai_help.types import ActiveSessionSummary

logger = logging.getLogger(__name__)

DEFAULT_FOLLOWUP_WINDOW_SECONDS = 1800
RESUMABLE_DIRNAME = "resumable"
ROUTER_REPLY_CHARS = 300
ROUTER_QUESTIONS = 4
_THREAD_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass
class ResumableSession:
    """One finished `!ask` thread, saved so it can be resumed.

    Attributes:
        thread_id: The thread's id (the first turn's session id).
        channel_key: The channel the thread was last active in (its id, or name
            without one), updated on each save. Threads belong to the caller,
            so a follow-up from any channel can resume them.
        caller_key: The service's session key (the caller).
        channel_name: That channel's name, for the router and logs.
        caller_username: The caller's login, for logs.
        turn: The number of the latest turn (1 after the first).
        finished_at: Wall-clock time the latest turn answered.
        questions: Every turn's question (and steered follow-ups), oldest first.
        last_reply: The latest reply as posted to chat.
        messages: The orchestrator conversation, ending with the latest final reply.
        document: The draft document's state (`DraftDocument.to_state`), or None.
        subagents: The completed `data` children (`SubagentManager.data_states`).
        context: The orchestrator tracker's counters (`ContextTracker.to_state`).
        history_cutoff: Wall-clock time of the newest chat line the thread has seen.
        metadata: The trusted request metadata the latest turn saw (without
            `recent_sessions`), so the next turn mentions only what changed.
        last_session_id: The latest turn's transcript session id.
        user_prefs_digest: Fingerprint of the caller's saved preferences the
            conversation reflects (`user_prefs_digest`), so the next turn notices
            changes made in between.
    """

    thread_id: str
    channel_key: str
    caller_key: str
    channel_name: str = ""
    caller_username: str = ""
    turn: int = 1
    finished_at: float = 0.0
    questions: list[str] = field(default_factory=list)
    last_reply: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)
    document: dict[str, Any] | None = None
    subagents: list[dict[str, Any]] = field(default_factory=list)
    context: dict[str, Any] = field(default_factory=dict)
    history_cutoff: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)
    last_session_id: str = ""
    user_prefs_digest: str = ""

    @property
    def prompt_tokens(self) -> int:
        """The prompt tokens of the conversation's latest completion."""
        return int(self.context.get("prompt_tokens") or 0)

    @property
    def completion_tokens(self) -> int:
        """The completion tokens of the conversation's latest completion."""
        return int(self.context.get("completion_tokens") or 0)

    @property
    def compaction_count(self) -> int:
        """How many times the orchestrator conversation was compacted."""
        return int(self.context.get("compaction_count") or 0)

    def expired(self, now: float, window: float) -> bool:
        """Whether the follow-up window after the latest reply has passed."""
        return now - self.finished_at > window

    def summary(self, now: float) -> ActiveSessionSummary:
        """The router's view of this thread (state `finished`).

        Args:
            now: Wall-clock time, for the age.

        Returns:
            The summary; its age is the time since the latest reply.
        """
        first = self.questions[0] if self.questions else ""
        later = tuple(self.questions[1:][-ROUTER_QUESTIONS:])
        reply = self.last_reply
        if len(reply) > ROUTER_REPLY_CHARS:
            reply = reply[: ROUTER_REPLY_CHARS - 1] + "…"
        return ActiveSessionSummary(
            session_id=self.thread_id,
            initial_question=first,
            steered_messages=later,
            age_seconds=max(0.0, now - self.finished_at),
            can_steer=False,
            state="finished",
            last_reply=reply,
            channel_name=self.channel_name,
        )

    def to_dict(self) -> dict[str, Any]:
        """The thread as JSON-safe data."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ResumableSession:
        """Rebuild a thread saved by `to_dict`.

        Args:
            data: The saved fields (unknown keys are ignored).

        Returns:
            The thread.

        Raises:
            ValueError: A required field is missing or has the wrong type.
        """
        known = {f.name for f in fields(cls)}
        values = {k: v for k, v in data.items() if k in known}
        for name in ("thread_id", "channel_key", "caller_key"):
            if not isinstance(values.get(name), str) or not values[name]:
                raise ValueError(f"saved thread has no {name}")
        if not isinstance(values.get("messages"), list) or not values["messages"]:
            raise ValueError("saved thread has no messages")
        session = cls(**values)
        session.turn = int(session.turn)
        session.finished_at = float(session.finished_at)
        session.history_cutoff = float(session.history_cutoff)
        session.questions = [str(q) for q in session.questions or []]
        session.subagents = [s for s in session.subagents or [] if isinstance(s, dict)]
        session.context = dict(session.context or {})
        session.metadata = dict(session.metadata or {})
        session.user_prefs_digest = str(session.user_prefs_digest or "")
        return session


class ResumableStore:
    """Saved `!ask` threads, in memory and on disk.

    Args:
        directory: Where thread files go (`<transcripts_dir>/resumable`), or None
            to keep them in memory only.
        window_seconds: How long after its latest reply a thread can be resumed
            (<= 0 disables saving and resuming).
        clock: Wall-clock time, replaceable in tests.
    """

    def __init__(
        self,
        directory: str | Path | None,
        window_seconds: float = DEFAULT_FOLLOWUP_WINDOW_SECONDS,
        *,
        clock: Callable[[], float] = time.time,
    ):
        self.directory = Path(directory) if directory else None
        self.window = float(window_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._sessions: dict[str, ResumableSession] = {}
        self._loaded = False

    @property
    def enabled(self) -> bool:
        """Whether threads are saved at all."""
        return self.window > 0

    def _path(self, thread_id: str) -> Path | None:
        if self.directory is None or not _THREAD_ID_RE.fullmatch(thread_id):
            return None
        return self.directory / f"{thread_id}.json"

    def _delete_file(self, thread_id: str) -> None:
        path = self._path(thread_id)
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Couldn't delete saved !ask thread %s", path, exc_info=True)

    def load(self) -> int:
        """Load saved threads from disk once, deleting expired or unreadable files.

        Returns:
            How many threads were loaded.
        """
        with self._lock:
            return self._load_locked()

    def _load_locked(self) -> int:
        if self._loaded:
            return 0
        self._loaded = True
        if not self.enabled or self.directory is None or not self.directory.is_dir():
            return 0
        now = self._clock()
        loaded = 0
        for path in sorted(self.directory.glob("*.json")):
            try:
                session = ResumableSession.from_dict(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Deleting unreadable saved !ask thread %s: %r", path, exc)
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if session.expired(now, self.window) or path.stem != session.thread_id:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if session.thread_id not in self._sessions:
                self._sessions[session.thread_id] = session
                loaded += 1
        for path in self.directory.glob("*.tmp"):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return loaded

    def _prune_locked(self) -> list[str]:
        now = self._clock()
        expired = [tid for tid, s in self._sessions.items() if s.expired(now, self.window)]
        for tid in expired:
            del self._sessions[tid]
        return expired

    def prune(self) -> int:
        """Drop expired threads and their files.

        Returns:
            How many threads were dropped.
        """
        with self._lock:
            __ = self._load_locked()
            expired = self._prune_locked()
        for tid in expired:
            self._delete_file(tid)
        return len(expired)

    def threads_for(self, caller_key: str) -> list[ResumableSession]:
        """A caller's live threads in every channel, oldest reply first (not copies).

        Args:
            caller_key: The service's session key (the caller).

        Returns:
            The threads; treat them as read-only.
        """
        if not self.enabled:
            return []
        with self._lock:
            __ = self._load_locked()
            expired = self._prune_locked()
            out = [s for s in self._sessions.values() if s.caller_key == caller_key]
        for tid in expired:
            self._delete_file(tid)
        return sorted(out, key=lambda s: s.finished_at)

    def open_until(self) -> dict[str, float]:
        """Each thread that can still be resumed, and the wall-clock time its window closes.

        Doesn't load or prune: threads not loaded yet are left out.
        """
        if not self.enabled:
            return {}
        now = self._clock()
        with self._lock:
            return {
                tid: s.finished_at + self.window
                for tid, s in self._sessions.items() if not s.expired(now, self.window)
            }

    def has_any(self, caller_key: str) -> bool:
        """Whether the caller has a live thread in any channel."""
        return bool(self.threads_for(caller_key))

    def get_copy(self, thread_id: str) -> ResumableSession | None:
        """A deep copy of one live thread, safe to change, or None.

        Args:
            thread_id: The thread's id.

        Returns:
            The copy, or None if there is no such live thread.
        """
        if not self.enabled:
            return None
        with self._lock:
            __ = self._load_locked()
            expired = self._prune_locked()
            session = self._sessions.get(thread_id)
            copied = copy.deepcopy(session) if session is not None else None
        for tid in expired:
            self._delete_file(tid)
        return copied

    def put(self, session: ResumableSession) -> None:
        """Save a thread in memory, replacing its earlier turn (call `persist` after).

        Args:
            session: The thread after its latest turn.
        """
        if not self.enabled:
            return
        with self._lock:
            __ = self._load_locked()
            self._sessions[session.thread_id] = session

    def persist(self, thread_id: str) -> bool:
        """Write one thread to disk atomically. Blocking: run it in a thread.

        Args:
            thread_id: The thread's id.

        Returns:
            Whether the file was written.
        """
        path = self._path(thread_id)
        if path is None or not self.enabled:
            return False
        with self._file_lock:
            with self._lock:
                session = self._sessions.get(thread_id)
                if session is None:
                    return False
                text = json.dumps(session.to_dict(), ensure_ascii=False)
            tmp = path.with_name(f"{path.stem}.{uuid.uuid4().hex[:6]}.tmp")
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                __ = tmp.write_text(text, encoding="utf-8")
                os.replace(tmp, path)
            except OSError:
                logger.warning("Couldn't save !ask thread %s", path, exc_info=True)
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                return False
        return True

    def discard(self, thread_id: str) -> None:
        """Forget one thread and delete its file.

        Args:
            thread_id: The thread's id.
        """
        with self._lock:
            __ = self._sessions.pop(thread_id, None)
        with self._file_lock:
            self._delete_file(thread_id)
