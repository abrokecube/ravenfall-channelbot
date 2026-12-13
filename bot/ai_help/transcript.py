"""Session transcripts: a JSONL event log and a short Markdown timeline per session.

Files are written live: the header goes out when the session opens, each event
is appended as it happens, and the footer (and the Markdown "Result") when it
closes. All file I/O runs on one background writer thread fed by a queue, so
chat never waits on the disk and lines from different event loops keep their
order. `flush()` and `close()` wait for what was queued so far to reach the disk.

Events recorded after `close()` (a research answer delivered after its parent
gave up, say) are still appended: in the JSONL after the footer with
`"late": true`, and in the Markdown under an `## After close` heading.

One action is one line: events raised while a tool call runs (the spawn a
`delegate_task` starts, the KB write a `kb_write_note` makes) are folded into
that call's `tool_call` record as `effects` instead of getting lines of their own.
Tool calls are recorded when they finish; slow ones also get a `tool_start` line.

Each chat line the bot sends for a session is a `chat_sent` event (`text`, and
`at`, its wall-clock send time), never folded into a tool call. `!aisessions`
rebuilds the conversation viewers saw from these (`bot/ai_help/chat_transcript.py`).

Each LLM completion is an `llm_usage` event (`agent`, `model`, token counts,
`cache_hit_pct`, `tool_choice`, `session_id`), written to the JSONL only, so
prompt cache hits can be checked step by step.

Each session also gets a `.log` file with the ordinary Python log records
(`bot.ai_help` and `bot.cogs.ai_help`) emitted while it ran. The session is found
through the `CURRENT_TRANSCRIPT` context variable, which the `!ask` service, the
researcher and the subagent manager set when a session starts; asyncio child
tasks and `asyncio.to_thread` inherit it. Callbacks that cross from one session
or loop to another set it explicitly with `use_transcript()`. The same variable
gives every `ai_help.log` line a `[session_id]` prefix (`-` outside a session),
and each session logs one INFO line there when it starts and one when it ends.

Layout: `<dir>/<YYYY-MM-DD>/<HHMMSS>_<trigger>_<session_id>.jsonl`, `.md` and `.log`.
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
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bot.ai_help.types import Usage

logger = logging.getLogger(__name__)

RESULT_PREVIEW_CHARS = 600
AGENT_NOTE_MAX_CHARS = 500
TRUNCATED_FULL_MAX_CHARS = 20_000


def new_session_id() -> str:
    """A short random id for a session."""
    return uuid.uuid4().hex[:12]


def _preview(value: Any, limit: int = RESULT_PREVIEW_CHARS) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + f"… (+{len(text) - limit} chars)"


def _format_context(entry: dict[str, int]) -> str:
    """`123,456 / 750,000 tokens (16.5%), peak 200,000`, or `/ off` without a limit."""
    tokens, limit = entry["tokens"], entry["limit"]
    if limit > 0:
        text = f"{tokens:,} / {limit:,} tokens ({tokens / limit:.1%})"
    else:
        text = f"{tokens:,} tokens / off"
    if entry["peak"] > tokens:
        text += f", peak {entry['peak']:,}"
    return text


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


# The session whose code is running now: its `.log` file gets this context's log records and
# `ai_help.log` lines get its id. Set by whoever starts a session; tasks and threads inherit it.
CURRENT_TRANSCRIPT: ContextVar["Transcript | None"] = ContextVar("ai_help_current_transcript", default=None)


@contextmanager
def use_transcript(transcript: "Transcript | None") -> Iterator[None]:
    """Makes `transcript` the current session for the code inside the block."""
    token = CURRENT_TRANSCRIPT.set(transcript)
    try:
        yield
    finally:
        CURRENT_TRANSCRIPT.reset(token)


def _record_transcript(record: logging.LogRecord) -> "Transcript | None":
    explicit = getattr(record, "ai_transcript", None)
    return explicit if isinstance(explicit, Transcript) else CURRENT_TRANSCRIPT.get()


class ToolCallScope:
    """The tool call running in this context: events for its transcript become its effects."""

    __slots__ = ("transcript", "effects", "open")

    def __init__(self, transcript: "Transcript"):
        self.transcript = transcript
        self.effects: list[dict[str, Any]] = []
        self.open = True


# Set by `_run_tool` in client.py while a tool runs. A subagent's task resets it, so the
# child's own events never fold into the parent's tool call.
CURRENT_TOOL_CALL: ContextVar[ToolCallScope | None] = ContextVar("ai_help_current_tool_call", default=None)

# Kinds that are always lines of their own, even inside a tool call.
UNFOLDED_KINDS = frozenset({
    "tool_call", "tool_start", "session_digest", "chat_sent", "chat_truncated", "llm_usage", "agent_note",
})
# Kinds written to the JSONL only: one line per completion would double the
# Markdown timeline, and its footer already has the totals.
JSONL_ONLY_KINDS = frozenset({"llm_usage"})


SESSION_LOG_FORMAT = "[{asctime}.{msecs:03.0f}] [{levelname:<8}] {name}: {message}"
AI_HELP_LOG_FORMAT = "[{asctime}.{msecs:03.0f}] [{levelname:<8}] [{ai_session}] {name}: {message}"
SESSION_LOGGERS = ("bot.ai_help", "bot.cogs.ai_help")


class SessionLogHandler(logging.Handler):
    """Appends each record to the current session's `.log` file, if there is one."""

    def __init__(self, level: int = logging.DEBUG):
        super().__init__(level)
        self.setFormatter(logging.Formatter(SESSION_LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S", style="{"))

    def emit(self, record: logging.LogRecord) -> None:
        transcript = _record_transcript(record)
        if transcript is None or transcript.directory is None:
            return
        try:
            transcript.append_log(self.format(record) + "\n")
        except Exception:
            self.handleError(record)


class SessionIdFilter(logging.Filter):
    """Sets `record.ai_session` to the current session's id, or `-` outside a session."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "ai_session"):
            transcript = _record_transcript(record)
            record.ai_session = transcript.session_id if transcript is not None else "-"
        return True


def install_session_logging(logger_names: tuple[str, ...] = SESSION_LOGGERS) -> None:
    """Routes AI help log records to per-session `.log` files and prefixes `ai_help.log`.

    Adds a `SessionLogHandler` to each logger, and gives the file handlers already on
    them a `SessionIdFilter` and a format with `[session_id]`. Safe to call again.
    """
    for name in logger_names:
        target = logging.getLogger(name)
        if not any(isinstance(h, SessionLogHandler) for h in target.handlers):
            target.addHandler(SessionLogHandler())
        for handler in target.handlers:
            if not isinstance(handler, logging.FileHandler):
                continue
            if not any(isinstance(f, SessionIdFilter) for f in handler.filters):
                handler.addFilter(SessionIdFilter())
                handler.setFormatter(logging.Formatter(AI_HELP_LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S", style="{"))


class Transcript:
    """One session's log.

    Args:
        directory: The transcripts folder, or None to keep nothing on disk.
        trigger: "ask", "research", "audit", "data" or "invalidation".
        session_id: The session's id; a new one if None.
        parent: The session that started this one (a data child's `!ask`). Token usage
            and the tools used are also counted there.
        header: Who, where and what: channel, caller, question, models.
    """

    def __init__(
        self,
        directory: str | Path | None,
        trigger: str,
        session_id: str | None = None,
        *,
        parent: "Transcript | None" = None,
        **header: Any,
    ):
        self.directory = Path(directory) if directory else None
        self.parent = parent
        self.tools_used: set[str] = set()
        self.trigger = trigger
        self.session_id = session_id or new_session_id()
        self.started = datetime.now(UTC)
        self._t0 = time.monotonic()
        self.header = {"session_id": self.session_id, "trigger": trigger, "started_at": self.started.isoformat(), **header}
        self.events: list[dict[str, Any]] = []
        self.usage = Usage()
        self.context: dict[str, dict[str, int]] = {}
        self.steps = 0
        self.errors: list[str] = []
        self.final_reply: str | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._late_heading_written = False
        self._open_files()
        parent = header.get("parent_session_id")
        follow_up = header.get("follow_up")
        resumed_from = header.get("resumed_from")
        logger.info(
            "session start: %s %s channel=%s caller=%s%s%s",
            trigger, self.session_id, header.get("channel"), header.get("caller"),
            f" parent={parent}" if parent else "",
            (f" resumed follow_up={follow_up} from={resumed_from or '?'}" if follow_up or resumed_from else ""),
            extra={"ai_transcript": self},
        )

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
    def log_path(self) -> Path | None:
        day = self._day_dir()
        return day / f"{self.stem}.log" if day is not None else None

    def append_log(self, text: str) -> None:
        """Appends already formatted log lines to this session's `.log` file."""
        path = self.log_path
        if path is not None:
            _writer.append(path, text)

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
            "parent_session_id", "task_id", "follow_up", "resumed_from", "job_id", "queue_wait_s", "models",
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
        if kind == "agent_note":
            return f"- `{e['t']:>8.2f}s` [{e.get('agent', '')}] note: {_preview(e.get('text', ''), AGENT_NOTE_MAX_CHARS)}"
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
        _writer.append(jsonl, _json_line(record))
        if record["kind"] in JSONL_ONLY_KINDS:
            return
        md_text = self._markdown_event(record) + "\n"
        if record.get("late") and not self._late_heading_written:
            self._late_heading_written = True
            md_text = "\n## After close\n\n" + md_text
        _writer.append(md, md_text)

    def event(self, kind: str, **data: Any) -> None:
        """Records one event, e.g. a tool call, a delegation or a side effect.

        Inside one of this session's tool calls the event becomes an effect of that call.
        """
        scope = CURRENT_TOOL_CALL.get() if kind not in UNFOLDED_KINDS else None
        with self._lock:
            record: dict[str, Any] = {"t": round(time.monotonic() - self._t0, 3), "kind": kind, **data}
            if scope is not None and scope.transcript is self and scope.open:
                scope.effects.append(record)
                return
            if self._closed:
                record["late"] = True
            self.events.append(record)
            self._append_record(record)

    def tool_call(
        self,
        agent: str,
        name: str,
        arguments: Any,
        result: Any,
        duration: float,
        error: str | None = None,
        *,
        scope: ToolCallScope | None = None,
    ) -> None:
        """Records a tool call with a preview of its result, and ends its `scope` (its effects)."""
        data: dict[str, Any] = {
            "agent": agent,
            "tool": name,
            "arguments": arguments,
            "duration_s": round(duration, 3),
            "result": _preview(result),
            "error": error,
        }
        self._note_tool(name)
        if scope is None:
            self.event("tool_call", **data)
            return
        with self._lock:
            scope.open = False
            if scope.effects:
                data["effects"] = list(scope.effects)
        self.event("tool_call", **data)

    def _note_tool(self, name: str) -> None:
        with self._lock:
            self.tools_used.add(name)
        if self.parent is not None:
            self.parent._note_tool(name)

    def used_tool(self, name: str) -> bool:
        """Whether this session or one of its child sessions called the tool."""
        with self._lock:
            return name in self.tools_used

    def iter_events(self) -> Iterator[dict[str, Any]]:
        """Every event, with tool call effects listed right after their tool call."""
        with self._lock:
            events = list(self.events)
        for e in events:
            yield e
            yield from e.get("effects") or ()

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
        if self.parent is not None:
            self.parent.add_usage(usage, count_step=False)

    def llm_usage(
        self,
        agent: str,
        model: str,
        usage: Usage,
        *,
        tool_choice: str | None = None,
        session_id: str | None = None,
        **extra: Any,
    ) -> None:
        """Records one completion's token use and prompt cache hits (JSONL only).

        Doesn't add to the session's totals; `add_usage` does that.

        Args:
            agent: The agent that made the request.
            model: The model id.
            usage: The completion's token counts.
            tool_choice: The request's effective tool choice (`"auto"`, `"none"`), or
                None when it offered no tools.
            session_id: The cache session id sent with the request.
            **extra: More fields, e.g. `purpose="compaction"`.
        """
        self.event(
            "llm_usage", agent=agent, model=model, **usage.as_telemetry(),
            tool_choice=tool_choice, session_id=session_id, **extra,
        )

    def note_context(self, agent: str, tokens: int, limit: int) -> None:
        """Records the size of an agent's latest request and its compaction limit.

        Args:
            agent: The agent whose conversation it is.
            tokens: The latest completion's prompt plus completion tokens.
            limit: The compaction limit (0 when compaction is off).
        """
        if tokens <= 0:
            return
        with self._lock:
            entry = self.context.setdefault(agent, {"tokens": 0, "peak": 0, "limit": limit})
            entry["tokens"] = tokens
            entry["peak"] = max(entry["peak"], tokens)
            entry["limit"] = limit

    def error(self, message: str) -> None:
        with self._lock:
            self.errors.append(message)
        self.event("error", message=message)

    def record_truncated(
        self,
        *,
        full_text: str,
        sent_text: str,
        source: str,
        budget: int | None = None,
        parent_session_id: str | None = None,
    ) -> None:
        """Records a truncated chat message so the session page can show the full text as a backup.

        Args:
            full_text: The full untruncated message before trimming.
            sent_text: The shortened message that was sent to chat.
            source: Where truncation happened (e.g. `park`, `steer`, `final`,
                `document_headline`, `research`).
            budget: UTF-16 budget that forced truncation, if known.
            parent_session_id: Parent `!ask` session id when recorded from a
                research/audit job.
        """
        full = full_text.strip()
        sent = sent_text.strip()
        if not full:
            return
        stored_full = (
            full
            if len(full) <= TRUNCATED_FULL_MAX_CHARS
            else full[:TRUNCATED_FULL_MAX_CHARS] + f"\n… (+{len(full) - TRUNCATED_FULL_MAX_CHARS} chars)"
        )
        data: dict[str, Any] = {
            "source": source,
            "full_chars": len(full),
            "sent_chars": len(sent),
            "full_text": stored_full,
            "sent_text": sent,
        }
        if budget is not None:
            data["budget"] = budget
        if parent_session_id:
            data["parent_session_id"] = parent_session_id
        logger.warning(
            "Chat message truncated (%s: %d -> %d chars, budget=%s)",
            source, len(full), len(sent), budget,
        )
        self.event("chat_truncated", **data)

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
            "context": {agent: dict(entry) for agent, entry in self.context.items()},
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
        ]
        for agent, entry in (footer.get("context") or {}).items():
            lines.append(f"- context ({agent}): {_format_context(entry)}")
        lines += [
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
        usage = footer["usage"]
        parent = self.header.get("parent_session_id")
        logger.info(
            "session end: %s %s channel=%s caller=%s outcome=%s duration=%.1fs tokens=%s/%s (cached %s)%s%s",
            self.trigger, self.session_id, self.header.get("channel"), self.header.get("caller"),
            outcome or ("error" if self.errors else "done"), footer["duration_s"],
            usage["prompt"], usage["completion"], usage["cached"],
            "".join(
                f" context[{agent}]={entry['tokens']}/{entry['limit'] or 'off'}"
                for agent, entry in footer["context"].items()
            ),
            f" parent={parent}" if parent else "",
            extra={"ai_transcript": self},
        )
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
