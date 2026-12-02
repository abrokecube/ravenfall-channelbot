"""Session transcripts: a JSONL event log and a short Markdown timeline per session.

Events are kept in memory and written when the session ends (in a worker thread),
so chat never waits on file I/O. Long researcher runs call `flush()` along the way.

Layout: `<dir>/<YYYY-MM-DD>/<HHMMSS>_<trigger>_<session_id>.jsonl` and `.md`.
"""

from __future__ import annotations

import asyncio
import json
import logging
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


class Transcript:
    """One session's log.

    Args:
        directory: The transcripts folder, or None to keep nothing on disk.
        trigger: "ask", "research" or "invalidation".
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

    def _paths(self) -> tuple[Path, Path] | None:
        if self.directory is None:
            return None
        day = self.directory / self.started.strftime("%Y-%m-%d")
        stem = f"{self.started.strftime('%H%M%S')}_{self.trigger}_{self.session_id}"
        return day / f"{stem}.jsonl", day / f"{stem}.md"

    def event(self, kind: str, **data: Any) -> None:
        """Records one event, e.g. a tool call, a delegation or a side effect."""
        with self._lock:
            self.events.append({"t": round(time.monotonic() - self._t0, 3), "kind": kind, **data})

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

    def _markdown(self, footer: dict[str, Any]) -> str:
        h = self.header
        lines = [f"# {self.trigger} {self.session_id}", ""]
        for key in ("started_at", "channel", "caller", "caller_role", "question", "parent_session_id", "models"):
            if h.get(key) is not None:
                lines.append(f"- **{key}**: {h[key]}")
        lines += ["", "## Timeline", ""]
        for e in self.events:
            kind = e["kind"]
            if kind == "tool_call":
                err = f" **error**: {e['error']}" if e.get("error") else ""
                lines.append(
                    f"- `{e['t']:>8.2f}s` [{e['agent']}] `{e['tool']}` "
                    f"{_preview(e['arguments'], 200)} ({e['duration_s']}s){err}"
                )
            elif kind == "side_effect":
                extra = {k: v for k, v in e.items() if k not in ("t", "kind", "what")}
                lines.append(f"- `{e['t']:>8.2f}s` **{e['what']}** {_preview(extra, 300)}")
            else:
                extra = {k: v for k, v in e.items() if k not in ("t", "kind")}
                lines.append(f"- `{e['t']:>8.2f}s` {kind} {_preview(extra, 300)}")
        lines += [
            "",
            "## Result",
            "",
            f"- duration: {footer['duration_s']}s, steps: {footer['steps']}",
            f"- tokens: {footer['usage']}",
            f"- reply: {footer['final_reply']!r}",
        ]
        if footer["errors"]:
            lines.append(f"- errors: {footer['errors']}")
        return "\n".join(lines) + "\n"

    def _write(self) -> None:
        paths = self._paths()
        if paths is None:
            return
        jsonl, md = paths
        with self._lock:
            events = list(self.events)
        footer = self._footer()
        try:
            jsonl.parent.mkdir(parents=True, exist_ok=True)
            with jsonl.open("w", encoding="utf-8") as f:
                for record in ({"kind": "header", **self.header}, *events, {"kind": "footer", **footer}):
                    f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            md.write_text(self._markdown(footer), encoding="utf-8")
        except OSError:
            logger.warning("Couldn't write AI help transcript %s", jsonl, exc_info=True)

    async def flush(self) -> None:
        """Writes what there is so far."""
        await asyncio.to_thread(self._write)

    async def close(self, final_reply: str | None = None) -> None:
        """Ends the session and writes it out."""
        if final_reply is not None:
            self.final_reply = final_reply
        self._closed = True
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
