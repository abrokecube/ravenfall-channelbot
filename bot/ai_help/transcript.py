"""Session transcripts: a JSONL event log and a short Markdown timeline per session.

Files are written live: the header goes out when the session opens, each event
is appended as it happens, and the footer (and the Markdown "Result") when it
closes. All file I/O runs on one background writer thread fed by a queue, so
chat never waits on the disk and lines from different event loops keep their
order. `flush()` and `close()` wait for what was queued so far to reach the disk.

Events recorded after `close()` (a research answer delivered after its parent
gave up, say) are still appended: in the JSONL after the footer with
`"late": true`, and in the Markdown under an `## After close` heading.

Layout: `<dir>/<YYYY-MM-DD>/<HHMMSS>_<trigger>_<session_id>.jsonl` and `.md`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import shutil
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bot.ai_help.types import Usage

logger = logging.getLogger(__name__)

RESULT_PREVIEW_CHARS = 600


def new_session_id() -> str:
    """A short random id for a session."""
    return uuid.uuid4().hex[:12]


def _preview(value: Any, limit: int = RESULT_PREVIEW_CHARS) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + f"… (+{len(text) - limit} chars)"


def _json_line(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, default=str) + "\n"


class _FileWriter:
    """One daemon thread that appends text to files, in the order it was queued.

    Each batch (everything queued while the last batch was written) is grouped by
    file, so a busy session opens each of its files once per batch.
    """

    def __init__(self) -> None:
        self._queue: queue.SimpleQueue[tuple[Path, str] | threading.Event] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._start_lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="ai-help-transcript-writer", daemon=True)
                self._thread.start()

    def append(self, path: Path, text: str) -> None:
        """Queues `text` to be appended to `path` (folders are created as needed)."""
        self._queue.put((path, text))
        self._ensure_thread()

    def drain(self, timeout: float | None = 10.0) -> bool:
        """Blocks until everything queued before this call is on disk."""
        done = threading.Event()
        self._queue.put(done)
        self._ensure_thread()
        return done.wait(timeout)

    def _run(self) -> None:
        while True:
            items = [self._queue.get()]
            while True:
                try:
                    items.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            self._write_batch(items)

    @staticmethod
    def _write_batch(items: list[tuple[Path, str] | threading.Event]) -> None:
        # Keep order: write runs of file appends, then release drain waiters at their place.
        pending: dict[Path, list[str]] = {}

        def _flush() -> None:
            for path, parts in pending.items():
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("a", encoding="utf-8") as f:
                        f.write("".join(parts))
                except OSError:
                    logger.warning("Couldn't write AI help transcript %s", path, exc_info=True)
            pending.clear()

        for item in items:
            if isinstance(item, threading.Event):
                _flush()
                item.set()
            else:
                path, text = item
                pending.setdefault(path, []).append(text)
        _flush()


_writer = _FileWriter()


def drain_writes(timeout: float | None = 10.0) -> bool:
    """Blocks until every transcript write queued so far is on disk (for shutdown and tests)."""
    return _writer.drain(timeout)


async def drain_writes_async(timeout: float | None = 10.0) -> bool:
    """`drain_writes` without blocking the event loop."""
    return await asyncio.to_thread(_writer.drain, timeout)


class Transcript:
    """One session's log.

    Args:
        directory: The transcripts folder, or None to keep nothing on disk.
        trigger: "ask", "research", "audit", "data" or "invalidation".
        session_id: The session's id; a new one if None.
        header: Who, where and what: channel, caller, question, models.
    """

    def __init__(
        self,
        directory: str | Path | None,
        trigger: str,
        session_id: str | None = None,
        **header: Any,
    ):
        self.directory = Path(directory) if directory else None
        self.trigger = trigger
        self.session_id = session_id or new_session_id()
        self.started = datetime.now(UTC)
        self._t0 = time.monotonic()
        self.header = {"session_id": self.session_id, "trigger": trigger, "started_at": self.started.isoformat(), **header}
        self.events: list[dict[str, Any]] = []
        self.usage = Usage()
        self.steps = 0
        self.errors: list[str] = []
        self.final_reply: str | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._late_heading_written = False
        self._open_files()

    # Paths

    @property
    def stem(self) -> str:
        """`HHMMSS_<trigger>_<session_id>`, the shared name of this session's files."""
        return f"{self.started.strftime('%H%M%S')}_{self.trigger}_{self.session_id}"

    def _day_dir(self) -> Path | None:
        if self.directory is None:
            return None
        return self.directory / self.started.strftime("%Y-%m-%d")

    def _paths(self) -> tuple[Path, Path] | None:
        day = self._day_dir()
        if day is None:
            return None
        return day / f"{self.stem}.jsonl", day / f"{self.stem}.md"

    @property
    def jsonl_path(self) -> Path | None:
        paths = self._paths()
        return paths[0] if paths else None

    @property
    def md_path(self) -> Path | None:
        paths = self._paths()
        return paths[1] if paths else None

    @property
    def closed(self) -> bool:
        return self._closed

    # Writing

    def _open_files(self) -> None:
        paths = self._paths()
        if paths is None:
            return
        jsonl, md = paths
        _writer.append(jsonl, _json_line({"kind": "header", **self.header}))
        _writer.append(md, self._markdown_header())

    def _markdown_header(self) -> str:
        h = self.header
        lines = [f"# {self.trigger} {self.session_id}", ""]
        for key in (
            "started_at", "channel", "caller", "caller_role", "question",
            "parent_session_id", "task_id", "job_id", "queue_wait_s", "models",
        ):
            if h.get(key) is not None:
                lines.append(f"- **{key}**: {h[key]}")
        lines += ["", "## Timeline", ""]
        return "\n".join(lines) + "\n"

    @staticmethod
    def _markdown_event(e: dict[str, Any]) -> str:
        kind = e["kind"]
        if kind == "tool_call":
            err = f" **error**: {e['error']}" if e.get("error") else ""
            line = (
                f"- `{e['t']:>8.2f}s` [{e['agent']}] `{e['tool']}` "
                f"{_preview(e['arguments'], 200)} ({e['duration_s']}s){err}"
            )
            for effect in e.get("effects") or ():
                extra = {k: v for k, v in effect.items() if k not in ("t", "kind", "what")}
                label = effect.get("what") or effect["kind"]
                line += f"\n  - `{effect['t']:>8.2f}s` **{label}** {_preview(extra, 300)}"
            return line
        if kind == "side_effect":
            extra = {k: v for k, v in e.items() if k not in ("t", "kind", "what", "late")}
            return f"- `{e['t']:>8.2f}s` **{e['what']}** {_preview(extra, 300)}"
        extra = {k: v for k, v in e.items() if k not in ("t", "kind", "late")}
        return f"- `{e['t']:>8.2f}s` {kind} {_preview(extra, 300)}"

    def _append_record(self, record: dict[str, Any]) -> None:
        """Appends one event to both files. Call with `self._lock` held, to keep the order."""
        paths = self._paths()
        if paths is None:
            return
        jsonl, md = paths
        md_text = self._markdown_event(record) + "\n"
        if record.get("late") and not self._late_heading_written:
            self._late_heading_written = True
            md_text = "\n## After close\n\n" + md_text
        _writer.append(jsonl, _json_line(record))
        _writer.append(md, md_text)

    def event(self, kind: str, **data: Any) -> None:
        """Records one event, e.g. a tool call, a delegation or a side effect."""
        with self._lock:
            record: dict[str, Any] = {"t": round(time.monotonic() - self._t0, 3), "kind": kind, **data}
            if self._closed:
                record["late"] = True
            self.events.append(record)
            self._append_record(record)

    def tool_call(self, agent: str, name: str, arguments: Any, result: Any, duration: float, error: str | None = None) -> None:
        """Records a tool call with a preview of its result."""
        self.event(
            "tool_call",
            agent=agent,
            tool=name,
            arguments=arguments,
            duration_s=round(duration, 3),
            result=_preview(result),
            error=error,
        )

    def side_effect(self, what: str, **data: Any) -> None:
        """Records something that changed the world: a paste, a KB write, notes marked stale."""
        self.event("side_effect", what=what, **data)

    def add_usage(self, usage: Usage, *, count_step: bool = True) -> None:
        """Accumulates token usage for the session.

        Args:
            usage: Token counts returned by a completion.
            count_step: Whether to increment the main agent step counter.
        """
        with self._lock:
            self.usage = self.usage + usage
            if count_step:
                self.steps += 1

    def error(self, message: str) -> None:
        with self._lock:
            self.errors.append(message)
        self.event("error", message=message)

    def _footer(self) -> dict[str, Any]:
        return {
            "finished_at": datetime.now(UTC).isoformat(),
            "duration_s": round(time.monotonic() - self._t0, 3),
            "steps": self.steps,
            "usage": {
                "prompt": self.usage.prompt_tokens,
                "completion": self.usage.completion_tokens,
                "cached": self.usage.cached_tokens,
            },
            "final_reply": self.final_reply,
            "errors": self.errors,
        }

    @staticmethod
    def _markdown_result(footer: dict[str, Any]) -> str:
        lines = [
            "",
            "## Result",
            "",
            f"- duration: {footer['duration_s']}s, steps: {footer['steps']}",
            f"- tokens: {footer['usage']}",
            f"- reply: {footer['final_reply']!r}",
        ]
        if footer.get("outcome"):
            lines.append(f"- outcome: {footer['outcome']}")
        if footer["errors"]:
            lines.append(f"- errors: {footer['errors']}")
        return "\n".join(lines) + "\n"

    def finish(self, final_reply: str | None = None, *, outcome: str | None = None) -> dict[str, Any] | None:
        """Ends the session and queues the footer, without waiting for the disk.

        Returns the footer, or None if the session was already closed.
        """
        with self._lock:
            if self._closed:
                return None
            if final_reply is not None:
                self.final_reply = final_reply
            self._closed = True
            footer = self._footer()
            if outcome is not None:
                footer["outcome"] = outcome
            paths = self._paths()
            if paths is not None:
                jsonl, md = paths
                _writer.append(jsonl, _json_line({"kind": "footer", **footer}))
                _writer.append(md, self._markdown_result(footer))
        return footer

    async def flush(self) -> None:
        """Waits until what was recorded so far is on disk."""
        if self.directory is not None:
            __ = await drain_writes_async()

    async def close(self, final_reply: str | None = None, *, outcome: str | None = None) -> None:
        """Ends the session, writes the footer and waits for it to reach the disk."""
        __ = self.finish(final_reply, outcome=outcome)
        await self.flush()


def cleanup_transcripts(directory: str | Path, retention_days: int, *, now: datetime | None = None) -> list[str]:
    """Deletes day folders older than `retention_days`. Returns the names removed."""
    root = Path(directory)
    if not root.is_dir() or retention_days <= 0:
        return []
    cutoff = ((now or datetime.now(UTC)) - timedelta(days=retention_days)).date()
    removed = []
    for child in root.iterdir():
        try:
            day = datetime.strptime(child.name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if child.is_dir() and day < cutoff:
            shutil.rmtree(child, ignore_errors=True)
            removed.append(child.name)
    return removed
