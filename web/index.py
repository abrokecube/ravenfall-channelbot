"""Which transcript files make up each conversation, across every day folder.

The bot writes `<dir>/<YYYY-MM-DD>/<HHMMSS>_<trigger>_<session_id>.jsonl` (see
`bot/ai_help/transcript.py`) and deletes whole day folders after the retention
period. A conversation's id is its thread id: the `thread_id` of its `!ask`
turns, or the session id of an `!aiaudit` with no `!ask` around it. A research
or audit file belongs to the thread of the `!ask` session that asked for it
(`parent_session_id`).

`refresh()` re-lists only day folders whose modification time changed, and
reads just the first line (the header) of each new file. It runs on a timer,
never per request, and the URL is only ever looked up in the index: no path is
built from it.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from bot.ai_help.chat_transcript import CHAT_TRIGGERS

logger = logging.getLogger(__name__)

THREAD_ID_RE = re.compile(r"^[0-9a-f]{12}$")
MAX_HEADER_BYTES = 64 * 1024


@dataclass(frozen=True)
class FileInfo:
    path: str
    session_id: str
    trigger: str
    thread_id: str | None
    parent_session_id: str | None


def read_header(path: Path) -> dict | None:
    try:
        with path.open("rb") as f:
            line = f.readline(MAX_HEADER_BYTES)
    except OSError:
        return None
    if not line.endswith(b"\n"):
        return None  # Not fully written yet
    try:
        header = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    return header if isinstance(header, dict) and header.get("kind") == "header" else None


class TranscriptIndex:
    """Thread id → transcript files. Thread-safe; `refresh()` does the disk work."""

    def __init__(self, directory: str | Path | None):
        self.directory = Path(directory) if directory else None
        self._lock = threading.Lock()
        self._day_stamps: dict[str, int] = {}
        self._day_files: dict[str, dict[str, FileInfo]] = {}
        # Files whose header wasn't readable yet, re-read on every refresh.
        self._unread: dict[str, set[str]] = {}
        self._threads: dict[str, tuple[str, ...]] = {}
        self._session_thread: dict[str, str] = {}
        self._day_threads: dict[str, frozenset[str]] = {}
        self.generation = 0

    def files_for(self, thread_id: str) -> tuple[str, ...]:
        with self._lock:
            return self._threads.get(thread_id, ())

    def thread_of_session(self, session_id: str) -> str | None:
        with self._lock:
            return self._session_thread.get(session_id)

    def threads_since(self, day: str) -> set[str]:
        """Every conversation with a file in a day folder from `day` (`YYYY-MM-DD`) on."""
        with self._lock:
            return {t for d, threads in self._day_threads.items() if d >= day for t in threads}

    def known(self, thread_id: str) -> bool:
        with self._lock:
            return thread_id in self._threads

    def refresh(self) -> bool:
        """Picks up new and deleted files. Returns whether anything changed."""
        if self.directory is None:
            return False
        try:
            entries = [d for d in self.directory.iterdir() if d.is_dir()]
        except OSError:
            entries = []
        days: dict[str, Path] = {}
        for d in entries:
            try:
                datetime.strptime(d.name, "%Y-%m-%d")
            except ValueError:
                continue
            days[d.name] = d
        changed = False
        for name in [n for n in self._day_stamps if n not in days]:
            del self._day_stamps[name]
            self._day_files.pop(name, None)
            self._unread.pop(name, None)
            changed = True
        for name, d in days.items():
            try:
                stamp = d.stat().st_mtime_ns
            except OSError:
                continue
            if self._day_stamps.get(name) == stamp and not self._unread.get(name):
                continue
            changed |= self._scan_day(name, d, relist=self._day_stamps.get(name) != stamp)
            self._day_stamps[name] = stamp
        if changed:
            self._rebuild()
        return changed

    def _scan_day(self, name: str, d: Path, *, relist: bool) -> bool:
        known = self._day_files.setdefault(name, {})
        unread = self._unread.setdefault(name, set())
        if relist:
            try:
                paths = {str(p): p for p in d.glob("*.jsonl")}
            except OSError:
                return False
        else:
            paths = {p: Path(p) for p in unread}
        changed = False
        if relist:
            for gone in [p for p in known if p not in paths]:
                del known[gone]
                changed = True
            unread.intersection_update(paths)
        for key, path in paths.items():
            if key in known:
                continue
            parts = path.stem.split("_", 2)
            if len(parts) != 3 or parts[1] not in CHAT_TRIGGERS:
                continue
            header = read_header(path)
            if header is None:
                unread.add(key)
                continue
            unread.discard(key)
            known[key] = FileInfo(
                path=key,
                session_id=str(header.get("session_id") or parts[2]),
                trigger=str(header.get("trigger") or parts[1]),
                thread_id=str(header["thread_id"]) if header.get("thread_id") else None,
                parent_session_id=str(header["parent_session_id"]) if header.get("parent_session_id") else None,
            )
            changed = True
        return changed

    def _rebuild(self) -> None:
        infos = [info for files in self._day_files.values() for info in files.values()]
        day_of = {info.path: day for day, files in self._day_files.items() for info in files.values()}
        session_thread: dict[str, str] = {}
        for info in infos:
            if info.trigger == "ask":
                session_thread[info.session_id] = info.thread_id or info.session_id
        threads: dict[str, list[str]] = {}
        for info in infos:
            if info.trigger == "ask":
                threads.setdefault(session_thread[info.session_id], []).append(info.path)
        # Subagents join their parent's thread; a subagent's own subagents (an audit a code
        # check started) wait until their parent has one. Standalone ones are their own thread.
        pending = sorted((info for info in infos if info.trigger != "ask"), key=lambda info: info.path)
        while pending:
            rest = []
            for info in pending:
                if info.parent_session_id:
                    thread = session_thread.get(info.parent_session_id)
                    if thread is None:
                        rest.append(info)
                        continue
                else:
                    thread = info.session_id
                session_thread[info.session_id] = thread
                threads.setdefault(thread, []).append(info.path)
            if len(rest) == len(pending):
                break  # The rest's `!ask` is gone
            pending = rest
        day_threads: dict[str, set[str]] = {}
        for thread, paths in threads.items():
            for path in paths:
                day_threads.setdefault(day_of[path], set()).add(thread)
        with self._lock:
            self._day_threads = {d: frozenset(t) for d, t in day_threads.items()}
            self._threads = {k: tuple(sorted(v)) for k, v in threads.items()}
            self._session_thread = session_thread
            self.generation += 1
