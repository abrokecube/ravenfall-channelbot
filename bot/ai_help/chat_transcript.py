"""`!aisessions`: the `!ask` conversations viewers saw, rebuilt from the session transcripts.

A conversation is an `!ask` thread (every turn sharing a `thread_id`), or an
`!aiaudit` with no `!ask` around it. Its lines are what chat saw, with their
UTC times:

- the caller's question, and their follow-ups (`steer` events, and later turns);
- every line the bot sent (`chat_sent` events), including research answers posted
  later, which the research transcript files under the asking session
  (`parent_session_id`);
- the orchestrator's tool calls, one line per run of calls between two chat lines,
  described in plain words ("Searched notes for "x", read the wiki page "Y"").

Transcripts written before `chat_sent` existed are rebuilt from their
`chat_update`, `deferred` and footer `final_reply` records instead.

Nothing here shows a session, thread or task id: a conversation is named by its
start time, and `!aisession <time>` finds it by that time. Times are UTC.

The index reads at most `MAX_LOOKBACK_S` (7 days) of transcript files and keeps
each parsed file until it changes on disk.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import statistics
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from bot.ai_help.sanitize import AI_PREFIX, INVISIBLE, utf16_len
from utils.markdown import md_escape
from utils.parse_duration import parse_time

logger = logging.getLogger(__name__)

# Added to the first chat message sent after a code check starts: a live link to the
# conversation (`sessions_hint()`), or this when the site is off.
SESSIONS_HINT = " • Follow it with !aisessions"
LIVE_HINT_PREFIX = " • Live: "
# A conversation's link id: `new_session_id()`, 12 lowercase hex characters.
THREAD_ID_RE = re.compile(r"[0-9a-f]{12}")
# The live link hint, as `_chat_text` strips it from sent lines.
_LIVE_HINT_RE = re.compile(r" • Live: (?:https?://)?\S+/s/[0-9a-f]{12}$")
# What older builds added instead; the paste strips them from their lines too.
OLD_SESSIONS_HINTS = (" · Follow it with !aisessions", " · Follow it with !aisessions --since=1d")
# Placeholders the bot posts while it works (`!ask`, and a follow-up to a running
# one). The paste leaves them out.
THINKING_REPLY = "Thinking..."
STEERING_REPLY = "Sending update..."
PLACEHOLDER_REPLIES = frozenset({THINKING_REPLY, STEERING_REPLY})

MAX_LOOKBACK_S = 7 * 86400
DEFAULT_SINCE_S = 86400
MIN_SINCE_S = 60
PASTE_CHAR_CAP = 250_000
MAX_RUN_CHARS = 400
DETAIL_CHARS = 50
PASTE_CACHE_SIZE = 200
CHAT_TRIGGERS = frozenset({"ask", "research", "audit", "data"})
# Tool calls the paste leaves out: `send_chat_update` is already its chat line.
SKIPPED_TOOLS = frozenset({"send_chat_update"})
# Events whose `text` went to chat as an update. Older builds logged the first
# update as `preliminary_reply`, a park acknowledgement as `interim_ack`, and an
# update after a follow-up as `steer_update`.
UPDATE_KINDS = frozenset({"chat_update", "deferred", "preliminary_reply", "interim_ack", "steer_update"})

_URL_RE = re.compile(r"https?://\S+")
_TASK_ID_RE = re.compile(r'"task_id"\s*:\s*"([^"]+)"')
_MONTHS = {
    name: i
    for i, names in enumerate(
        (
            ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
            ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
            ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"), ("dec", "december"),
        ),
        start=1,
    )
    for name in names
}


def _site_settings() -> tuple[str, str]:
    """(public URL, chat link base), read when needed: nothing here reads settings at import."""
    from bot.config import get_settings

    settings = get_settings()
    return settings.site_public_url, settings.site_link_base


def live_link(thread_id: str | None) -> str | None:
    """`https://rf.borkedcube.moe/s/<thread_id>` for chat, or None when the site is off.

    The thread id is the link's only secret, so it appears in public only inside these links.
    """
    if not thread_id or not THREAD_ID_RE.fullmatch(thread_id):
        return None
    _url, base = _site_settings()
    return f"{base}/s/{thread_id}" if base else None


def live_url(thread_id: str | None) -> str | None:
    """`https://rf.borkedcube.moe/s/<thread_id>` for pastes, or None when the site is off."""
    if not thread_id or not THREAD_ID_RE.fullmatch(thread_id):
        return None
    url, _base = _site_settings()
    return f"{url}/s/{thread_id}" if url else None


def sessions_hint(thread_id: str | None) -> str:
    """What the first message after a code check starts ends with: the live link, or `SESSIONS_HINT`."""
    link = live_link(thread_id)
    return f"{LIVE_HINT_PREFIX}{link}" if link else SESSIONS_HINT


def sessions_hint_len(thread_id: str | None) -> int:
    """UTF-16 units `sessions_hint(thread_id)` takes in a chat message."""
    return utf16_len(sessions_hint(thread_id))


def transcript_thread(transcript: Any) -> str | None:
    """The conversation a session's transcript belongs to: its `thread_id`, else its session id."""
    if transcript is None:
        return None
    header = getattr(transcript, "header", None) or {}
    return str(header.get("thread_id") or getattr(transcript, "session_id", "") or "") or None


# Time helpers


def _epoch(iso: Any) -> float | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC)


def clock(ts: float, *, seconds: bool = False) -> str:
    """`14:32` (or `14:32:05`) in UTC."""
    return _utc(ts).strftime("%H:%M:%S" if seconds else "%H:%M")


def day_label(ts: float) -> str:
    """`Dec 7` in UTC."""
    dt = _utc(ts)
    return f"{dt.strftime('%b')} {dt.day}"


def span_text(seconds: float) -> str:
    """`45s`, `2m05s`, `1h04m`, `2d03h`."""
    s = max(0, int(round(seconds)))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d{(s % 86400) // 3600:02d}h"


def range_text(seconds: float) -> str:
    """`7 days`, `1 day`, `12 hours`, `1 day 12 hours`, `90 minutes`."""
    s = int(seconds)
    days, rest = divmod(s, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts = []
    if days:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes and not days:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    return " ".join(parts) or "1 minute"


def last_range_text(seconds: float) -> str:
    """`last day`, `last 7 days`, `last 12 hours`."""
    text = range_text(seconds)
    return "last day" if text == "1 day" else f"last {text}"


def ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


# Parsing `--since`


@dataclass(frozen=True)
class SinceResult:
    """A parsed `--since`: the range in seconds, whether it was cut to 7 days, or why it failed."""

    seconds: float = DEFAULT_SINCE_S
    clamped: bool = False
    error: str | None = None


SINCE_ERROR = "Couldn't understand that duration — try --since=12h or --since=2d."


def parse_since(value: Any) -> SinceResult:
    """Parses `--since`: `12h`, `1d`, `2d12h`, `90m`, `1w`, `2 days`; a bare number is days.

    None means the default, 1 day. A range over 7 days is cut to 7 days.
    """
    if value is None:
        return SinceResult()
    if not isinstance(value, str):
        return SinceResult(error=SINCE_ERROR)
    text = value.strip().lower()
    if not text:
        return SinceResult(error=SINCE_ERROR)
    if re.fullmatch(r"\d+(\.\d+)?", text):
        seconds = float(text) * 86400
    else:
        seconds = parse_time(text)
    if seconds < MIN_SINCE_S:
        return SinceResult(error=SINCE_ERROR)
    if seconds > MAX_LOOKBACK_S:
        return SinceResult(MAX_LOOKBACK_S, clamped=True)
    return SinceResult(seconds)


# Parsing `!aisession <time>`


@dataclass(frozen=True)
class WhenQuery:
    """A start time typed for `!aisession`: `last`, or a UTC clock time with an optional date."""

    last: bool = False
    hour: int = 0
    minute: int = 0
    second: int | None = None
    month: int | None = None
    day: int | None = None

    def text(self) -> str:
        t = f"{self.hour:02d}:{self.minute:02d}" + (f":{self.second:02d}" if self.second is not None else "")
        if self.month is not None and self.day is not None:
            month = datetime(2000, self.month, 1).strftime("%b")
            return f"{month} {self.day} {t}"
        return t


_CLOCK = r"(\d{1,2}):(\d{2})(?::(\d{2}))?"


def parse_when(text: str) -> WhenQuery | None:
    """`last`, `14:32`, `14:32:05`, `Dec 6 22:41`, `December 6, 22:41` or `12-06 22:41`; None if not one."""
    clean = " ".join(str(text or "").replace(",", " ").split()).lower()
    if clean == "last":
        return WhenQuery(last=True)
    month = day = None
    m = re.fullmatch(_CLOCK, clean)
    if m is None:
        m = re.fullmatch(r"([a-z]+)\.? (\d{1,2}) " + _CLOCK, clean)
        if m is not None:
            month = _MONTHS.get(m.group(1))
            if month is None:
                return None
            day = int(m.group(2))
            hh, mm, ss = m.group(3), m.group(4), m.group(5)
        else:
            m = re.fullmatch(r"(\d{1,2})-(\d{1,2}) " + _CLOCK, clean)
            if m is None:
                return None
            month, day = int(m.group(1)), int(m.group(2))
            hh, mm, ss = m.group(3), m.group(4), m.group(5)
    else:
        hh, mm, ss = m.group(1), m.group(2), m.group(3)
    hour, minute = int(hh), int(mm)
    second = int(ss) if ss is not None else None
    if hour > 23 or minute > 59 or (second is not None and second > 59):
        return None
    if month is not None and not (1 <= month <= 12 and day is not None and 1 <= day <= 31):
        return None
    return WhenQuery(hour=hour, minute=minute, second=second, month=month, day=day)


# One transcript file


@dataclass
class ChatLine:
    """One line of a conversation.

    `role` is `question` (the line that opened the conversation or a turn),
    `follow_up`, `bot`, `tools` (a described run of tool calls), `writer` (the
    chat writer rewriting the orchestrator's brief into the reply; only the site
    shows it), or `truncated` (the full untruncated backup of a message trimmed
    for Twitch chat; only the site shows it). `channel` is the channel it was
    posted in (a conversation can move between channels), empty for tool runs,
    writer/truncated steps and when unknown. A `tools` line keeps its run's calls
    in `calls` (the site lists them; the paste shows only `text`), and a `writer`
    or `truncated` line its single step.
    """

    at: float
    role: str
    who: str
    text: str
    channel: str = ""
    calls: tuple[ToolCall, ...] = ()


@dataclass
class ToolCall:
    """One tool call, as the paste needs it.

    `origin` is the session it was made in, `line` its record's line in that
    transcript (the site loads its arguments and result from there), `agent` the
    agent that made it, and `duration` how long it took (None while running).
    """

    tool: str
    arguments: dict[str, Any]
    start: float
    failed: bool = False
    running: bool = False
    task_id: str | None = None
    duration: float | None = None
    line: int = -1
    origin: str = ""
    agent: str = ""


@dataclass(frozen=True)
class AgentNote:
    """One short narration line a subagent wrote before a batch of tool calls.

    `at` is its UTC epoch timestamp, `text` the note text, and `line` its 0-based
    line number in the transcript JSONL (-1 when not loaded from a file).
    """

    at: float
    text: str
    line: int = -1


@dataclass(frozen=True)
class TaskMessage:
    """A message a session sent one of its subagents with `task_message`.

    `at` is its UTC epoch timestamp, `task_id` the subagent's task (`t1`), `text`
    the message, and `line` the 0-based line of its record in the sender's JSONL.
    """

    at: float
    task_id: str
    text: str
    line: int = -1


@dataclass
class SessionFile:
    """What one `ask`, `research`, `audit` or `data` transcript says about the chat side of it.

    `calls` holds the orchestrator's tool calls, plus, when parsed with
    `steps=True`, every call a subagent made in its own transcript; `notes`
    holds the agent's narration lines (the orchestrator's, or a subagent's; with `steps=True` only).
    """

    path: str
    session_id: str
    trigger: str
    started: float
    channel_id: str = ""
    channel_name: str = ""
    caller: str = ""
    caller_user_id: str | None = None
    question: str = ""
    thread_id: str | None = None
    turn: int | None = None
    parent_session_id: str | None = None
    # A subagent's task in its parent's turn (`t1`), and the title its header gives, if any.
    task_id: str | None = None
    title: str = ""
    # The run of the same subagent this one continues (a `task_message` after it finished).
    resumed_from: str | None = None
    queue_wait_s: float = 0.0
    finished: float | None = None
    duration_s: float | None = None
    outcome: str | None = None
    final_reply: str | None = None
    # (line, parent_session_id) for each `chat_sent`; research lines name the asking session.
    sent: list[tuple[ChatLine, str | None]] = field(default_factory=list)
    steers: list[ChatLine] = field(default_factory=list)
    updates: list[ChatLine] = field(default_factory=list)
    posted: list[float] = field(default_factory=list)
    calls: list[ToolCall] = field(default_factory=list)
    notes: list[AgentNote] = field(default_factory=list)
    task_titles: dict[str, str] = field(default_factory=dict)
    # The task id of each subagent this session started, by the subagent's session id.
    spawned: dict[str, str] = field(default_factory=dict)
    # Messages this session sent its subagents (`task_message`), in order.
    task_messages: list[TaskMessage] = field(default_factory=list)
    # Each `chat_writer` event as a step (tool `chat_writer`), in order.
    writes: list[ToolCall] = field(default_factory=list)
    # Each `chat_truncated` event as `(step, parent_session_id)`, in order.
    truncations: list[tuple[ToolCall, str | None]] = field(default_factory=list)

    @property
    def thread(self) -> str:
        return self.thread_id or self.session_id


def _chat_text(text: str) -> str:
    """A sent chat line without the `[AI] ` prefix and the live link or `!aisessions` hint.

    The paste puts the prefix back on every bot line (`render_conversation`), so
    lines rebuilt from older transcripts, which never had it, get it too.
    """
    text = _LIVE_HINT_RE.sub("", text.removeprefix(AI_PREFIX).removesuffix(SESSIONS_HINT))
    for hint in OLD_SESSIONS_HINTS:
        text = text.removesuffix(hint)
    return text


def _args_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _failed(record: dict[str, Any]) -> bool:
    if record.get("error"):
        return True
    result = record.get("result")
    return isinstance(result, str) and result.lstrip().startswith('{"error"')


WRITER_TOOL = "chat_writer"
TRUNCATED_TOOL = "chat_truncated"


def _writer_step(record: dict[str, Any], at: float, line: int, origin: str) -> ToolCall:
    """A `chat_writer` event as a step: its sizes and fallback in `arguments`, its brief left in the file.

    Args:
        record: The event.
        at: When it was recorded (the writer's end).
        line: Its 0-based line in the transcript.
        origin: The session it's in.
    """
    duration = record.get("duration_s")
    duration = float(duration) if isinstance(duration, (int, float)) else None
    fallback = bool(record.get("fallback"))
    arguments: dict[str, Any] = {"fallback": fallback}
    for key in ("brief_chars", "reply_chars"):
        if isinstance(record.get(key), int):
            arguments[key] = record[key]
    return ToolCall(
        tool=WRITER_TOOL,
        arguments=arguments,
        start=at - (duration or 0.0),
        failed=fallback,
        duration=duration,
        line=line,
        origin=origin,
        agent="writer",
    )


def _truncated_step(record: dict[str, Any], at: float, line: int, origin: str) -> ToolCall:
    """A `chat_truncated` event as a step: its sizes and source in `arguments`, full text left in the file.

    Args:
        record: The event.
        at: When the truncation occurred.
        line: Its 0-based line in the transcript.
        origin: The session it's in.
    """
    arguments: dict[str, Any] = {}
    if record.get("source"):
        arguments["source"] = str(record["source"])
    for key in ("full_chars", "sent_chars", "budget"):
        if isinstance(record.get(key), int):
            arguments[key] = record[key]
    return ToolCall(
        tool=TRUNCATED_TOOL,
        arguments=arguments,
        start=at,
        failed=False,
        duration=None,
        line=line,
        origin=origin,
        agent="chat",
    )


def describe_writer(call: ToolCall) -> str:
    """A `chat_writer` step as a sentence, like "Rewrote brief for chat (1,234 → 210 characters)"."""
    if call.arguments.get("fallback"):
        return "Chat writer failed; sent brief directly"
    brief, reply = call.arguments.get("brief_chars"), call.arguments.get("reply_chars")
    if isinstance(brief, int) and isinstance(reply, int):
        return f"Rewrote brief for chat ({brief:,} → {reply:,} characters)"
    return "Rewrote brief for chat"


def describe_truncated(call: ToolCall) -> str:
    """A `chat_truncated` step as a sentence, like "Truncated in chat — full message saved (1,648 → 433 characters)"."""
    full, sent = call.arguments.get("full_chars"), call.arguments.get("sent_chars")
    if isinstance(full, int) and isinstance(sent, int):
        return f"Truncated in chat — full message saved ({full:,} → {sent:,} characters)"
    return "Truncated in chat — full message saved"


def parse_session_file(path: Path, *, steps: bool = False) -> SessionFile | None:
    """Parses one transcript, or None if it isn't one of `CHAT_TRIGGERS`.

    Args:
        path: The `.jsonl` file.
        steps: Also keep a subagent's own tool calls (the site shows them; the paste doesn't).
    """
    parts = path.stem.split("_", 2)
    if len(parts) != 3 or parts[1] not in CHAT_TRIGGERS:
        return None
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    records: list[dict[str, Any]] = []
    numbers: dict[int, int] = {}
    for number, raw in enumerate(raw_lines):
        try:
            record = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(record, dict):
            numbers[id(record)] = number
            records.append(record)
    if not records or records[0].get("kind") != "header":
        return None
    header = records[0]
    started = _epoch(header.get("started_at"))
    if started is None:
        return None
    caller = str(header.get("caller") or "")
    out = SessionFile(
        path=str(path),
        session_id=str(header.get("session_id") or parts[2]),
        trigger=str(header.get("trigger") or parts[1]),
        started=started,
        channel_id=str(header.get("channel_id") or ""),
        channel_name=str(header.get("channel") or ""),
        caller=caller,
        caller_user_id=str(header["caller_user_id"]) if header.get("caller_user_id") else None,
        question=str(header.get("question") or ""),
        thread_id=str(header["thread_id"]) if header.get("thread_id") else None,
        turn=header.get("turn") if isinstance(header.get("turn"), int) else None,
        parent_session_id=str(header["parent_session_id"]) if header.get("parent_session_id") else None,
        task_id=str(header["task_id"]) if header.get("task_id") else None,
        title=str(header.get("title") or "").strip(),
        resumed_from=str(header["resumed_from"]) if header.get("resumed_from") else None,
        queue_wait_s=float(header.get("queue_wait_s") or 0.0),
    )
    open_starts: list[tuple[str, str, float, int, str]] = []
    subagent = steps and out.trigger != "ask"

    def kept(record: dict[str, Any]) -> bool:
        return record.get("agent") == "orchestrator" or subagent

    def at_of(record: dict[str, Any]) -> float:
        return started + float(record.get("t") or 0.0)

    def channel_of(record: dict[str, Any]) -> str:
        # Lines record their channel when a follow-up moved the turn to another one.
        return str(record.get("channel") or out.channel_name)

    def take_task_message(record: dict[str, Any], line: int) -> None:
        task_id, text = str(record.get("task_id") or ""), str(record.get("text") or "").strip()
        if task_id and text:
            out.task_messages.append(TaskMessage(at_of(record), task_id, text, line))

    def take_spawn(record: dict[str, Any]) -> None:
        task_id, child = str(record.get("task_id") or ""), str(record.get("child_session_id") or "")
        if task_id and child:
            out.spawned.setdefault(child, task_id)

    def take_update(record: dict[str, Any]) -> None:
        text = str(record.get("text") or "")
        if text:
            out.updates.append(ChatLine(at_of(record), "bot", "", text, channel_of(record)))

    for record in records[1:]:
        kind = record.get("kind")
        if kind == "chat_sent":
            text = _chat_text(str(record.get("text") or ""))
            if text and text.strip() not in PLACEHOLDER_REPLIES:
                at = _epoch(record.get("at")) or at_of(record)
                parent = str(record["parent_session_id"]) if record.get("parent_session_id") else None
                out.sent.append((ChatLine(at, "bot", "", text, channel_of(record)), parent))
        elif kind == "subagent_spawn":
            take_spawn(record)
            task_id, title = str(record.get("task_id") or ""), str(record.get("title") or "").strip()
            if task_id and title:
                out.task_titles.setdefault(task_id, title)
        elif kind == "subagent_complete":
            task_id = str(record.get("task_id") or "")
            state = str(record.get("state") or "completed")
            out.calls.append(ToolCall(
                tool="task_done" if state != "cancelled" else "task_stopped",
                arguments={"agent": str(record.get("agent") or ""), "task_id": task_id},
                start=at_of(record),
                failed=state == "failed",
                line=numbers.get(id(record), -1),
                origin=out.session_id,
            ))
        elif kind == "steer":
            text = str(record.get("text") or "")
            if text:
                out.steers.append(ChatLine(at_of(record), "follow_up", caller, text, channel_of(record)))
        elif kind in UPDATE_KINDS:
            take_update(record)
        elif kind == "subagent_message":
            take_task_message(record, numbers.get(id(record), -1))
        elif kind == "tool_start":
            if kept(record):
                key = json.dumps(record.get("arguments"), sort_keys=True, default=str)
                open_starts.append((str(record.get("tool") or ""), key, at_of(record),
                                    numbers.get(id(record), -1), str(record.get("agent") or "")))
        elif kind == "tool_call":
            for effect in record.get("effects") or ():
                if not isinstance(effect, dict):
                    continue
                if effect.get("kind") in UPDATE_KINDS:
                    take_update(effect)
                elif effect.get("kind") == "subagent_spawn":
                    take_spawn(effect)
                elif effect.get("kind") == "subagent_message" and not _failed(record):
                    # A refused `task_message` (the child already finished) never reached it.
                    take_task_message(effect, numbers.get(id(record), -1))
            if not kept(record):
                continue
            tool = str(record.get("tool") or "")
            arguments = _args_dict(record.get("arguments"))
            key = json.dumps(record.get("arguments"), sort_keys=True, default=str)
            for i, (name, args_key, *_rest) in enumerate(open_starts):
                if name == tool and args_key == key:
                    del open_starts[i]
                    break
            duration = float(record.get("duration_s") or 0.0)
            call = ToolCall(
                tool=tool,
                arguments=arguments,
                start=at_of(record) - duration,
                failed=_failed(record),
                duration=duration,
                line=numbers.get(id(record), -1),
                origin=out.session_id,
                agent=str(record.get("agent") or ""),
            )
            if tool == "delegate_task":
                m = _TASK_ID_RE.search(str(record.get("result") or ""))
                if m is not None:
                    call.task_id = m.group(1)
                    title = str(arguments.get("title") or "").strip()
                    if title:
                        out.task_titles[call.task_id] = title
            out.calls.append(call)
        elif kind == "agent_note":
            if steps and kept(record):
                text = str(record.get("text") or "").strip()
                if text:
                    at = _epoch(record.get("at")) or at_of(record)
                    out.notes.append(AgentNote(at=at, text=text, line=numbers.get(id(record), -1)))
        elif kind == "chat_writer":
            out.writes.append(_writer_step(record, at_of(record), numbers.get(id(record), -1), out.session_id))
        elif kind == "chat_truncated":
            parent = str(record["parent_session_id"]) if record.get("parent_session_id") else None
            out.truncations.append((
                _truncated_step(record, at_of(record), numbers.get(id(record), -1), out.session_id),
                parent,
            ))
        elif kind == "posted":
            out.posted.append(at_of(record))
        elif kind == "footer":
            if isinstance(record.get("duration_s"), (int, float)):
                out.duration_s = float(record["duration_s"])
            # Older builds wrote no `finished_at`.
            out.finished = _epoch(record.get("finished_at")) or started + (out.duration_s or 0.0)
            out.outcome = str(record["outcome"]) if record.get("outcome") else None
            out.final_reply = str(record["final_reply"]) if record.get("final_reply") else None
    for name, args_key, start, number, agent in open_starts:
        try:
            arguments = _args_dict(json.loads(args_key))
        except ValueError:
            arguments = {}
        out.calls.append(ToolCall(tool=name, arguments=arguments, start=start, running=True,
                                  line=number, origin=out.session_id, agent=agent))
    for call in out.calls:
        # Task ids restart at `t1` every turn, so each call keeps its own turn's title.
        task_id = str(call.arguments.get("task_id") or "")
        if call.tool in _TASK_TOOLS and task_id in out.task_titles:
            call.arguments = {**call.arguments, TASK_TITLE_ARG: out.task_titles[task_id]}
    out.calls.sort(key=lambda c: c.start)
    return out


class ChatTranscriptIndex:
    """The last 7 days of `ask`, `research` and `audit` transcripts, parsed once per change.

    Args:
        directory: The `logs/ai_help` folder, or None for an empty index.
        now: Wall-clock seconds, replaceable in tests.
    """

    def __init__(self, directory: str | Path | None, *, now: Callable[[], float] = time.time):
        self.directory = Path(directory) if directory else None
        self._now = now
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[tuple[int, int], SessionFile | None]] = {}

    def scan(self) -> list[SessionFile]:
        """Every parsed transcript from the last 7 days (plus a day, for turns near the edge)."""
        if self.directory is None or not self.directory.is_dir():
            return []
        cutoff = (_utc(self._now()) - timedelta(seconds=MAX_LOOKBACK_S + 86400)).date()
        seen: set[str] = set()
        out: list[SessionFile] = []
        try:
            days = [d for d in self.directory.iterdir() if d.is_dir()]
        except OSError:
            logger.warning("Couldn't list %s", self.directory, exc_info=True)
            return []
        for day_dir in days:
            try:
                day = datetime.strptime(day_dir.name, "%Y-%m-%d").date()
            except ValueError:
                continue
            if day < cutoff:
                continue
            try:
                files = list(day_dir.glob("*.jsonl"))
            except OSError:
                continue
            for path in files:
                parts = path.stem.split("_", 2)
                if len(parts) != 3 or parts[1] not in CHAT_TRIGGERS:
                    continue
                key = str(path)
                try:
                    st = path.stat()
                except OSError:
                    continue
                stamp = (st.st_mtime_ns, st.st_size)
                seen.add(key)
                with self._lock:
                    cached = self._cache.get(key)
                if cached is not None and cached[0] == stamp:
                    parsed = cached[1]
                else:
                    parsed = parse_session_file(path)
                    with self._lock:
                        self._cache[key] = (stamp, parsed)
                if parsed is not None:
                    out.append(parsed)
        with self._lock:
            for key in [k for k in self._cache if k not in seen]:
                del self._cache[key]
        return out

    async def load(self) -> list[SessionFile]:
        """`scan()` off the event loop."""
        return await asyncio.to_thread(self.scan)


# Live state, from the service


@dataclass(frozen=True)
class LiveRequester:
    channel_id: str
    channel_name: str
    user_id: str | None
    login: str
    parent_session_id: str | None


@dataclass(frozen=True)
class LiveJob:
    """A queued (`position` from 1) or running (`position` 0) research or audit job."""

    session_id: str
    mode: str
    label: str
    position: int
    enqueued_at: float
    started_at: float | None
    requesters: tuple[LiveRequester, ...] = ()


@dataclass(frozen=True)
class LiveState:
    """What is running now: open `!ask` turns (by transcript session id) and research jobs."""

    ask_session_ids: frozenset[str] = frozenset()
    jobs: tuple[LiveJob, ...] = ()

    def live_ids(self) -> frozenset[str]:
        return self.ask_session_ids | frozenset(j.session_id for j in self.jobs if j.position == 0)


# Conversations


@dataclass
class Conversation:
    """One `!ask` thread or standalone audit, with the lines chat saw.

    `channel_id` and `channel_name` are where it started; `channels` lists every
    channel it was in, in order (a follow-up can come from another channel).
    """

    key: str
    channel_id: str
    channel_name: str
    owner: str
    owner_id: str | None
    start: float
    sessions: list[SessionFile] = field(default_factory=list)
    children: list[SessionFile] = field(default_factory=list)
    lines: list[ChatLine] = field(default_factory=list)
    running: bool = False
    outcome: str = "answered"
    turn_started: float = 0.0
    jobs: list[LiveJob] = field(default_factory=list)
    channels: list[str] = field(default_factory=list)

    @property
    def spans_channels(self) -> bool:
        return len(self.channels) > 1

    @property
    def last(self) -> float:
        return max([self.start, *(line.at for line in self.lines)])

    @property
    def session_ids(self) -> set[str]:
        return {s.session_id for s in self.sessions} | {c.session_id for c in self.children}

    def last_bot_line(self) -> str | None:
        for line in reversed(self.lines):
            if line.role == "bot":
                return line.text
        return None


@dataclass(frozen=True)
class Scope:
    """Whose conversations to show, in every channel. No user means everyone's.

    A chatter's conversations follow them across the bot's channels, so the
    history commands show all of them wherever they're used.
    """

    user_id: str | None = None
    login: str | None = None

    @property
    def everyone(self) -> bool:
        return self.user_id is None and self.login is None

    def owns(self, user_id: str | None, login: str) -> bool:
        if self.everyone:
            return True
        if self.user_id and user_id:
            return str(self.user_id) == str(user_id)
        return bool(self.login) and bool(login) and login.lower() == str(self.login).lower()

    def matches(self, conv: Conversation) -> bool:
        return self.owns(conv.owner_id, conv.owner)


def build_conversations(files: Iterable[SessionFile], live: LiveState | None = None) -> list[Conversation]:
    """Groups transcripts into conversations and builds each one's lines, newest first."""
    live = live or LiveState()
    files = list(files)
    asks = sorted((f for f in files if f.trigger == "ask"), key=lambda f: f.started)
    research = sorted((f for f in files if f.trigger != "ask"), key=lambda f: f.started)
    convs: dict[str, Conversation] = {}
    by_session: dict[str, Conversation] = {}
    for f in asks:
        conv = convs.get(f.thread)
        if conv is None:
            conv = Conversation(
                key=f.thread, channel_id=f.channel_id, channel_name=f.channel_name,
                owner=f.caller, owner_id=f.caller_user_id, start=f.started,
            )
            convs[f.thread] = conv
        conv.sessions.append(f)
        by_session[f.session_id] = conv
    starts = {f.session_id: f.started for f in files}
    sessions = {f.session_id: f for f in files}
    for f in research:
        # Until 2026-12-16 a research job that started at once could miss its task id in its
        # header; its parent's `subagent_spawn` has it.
        asker = sessions.get(f.parent_session_id or "")
        if f.task_id is None and asker is not None:
            f.task_id = asker.spawned.get(f.session_id)
    routed: dict[str, list[ChatLine]] = {}
    for f in research:
        parent_conv = by_session.get(f.parent_session_id) if f.parent_session_id else None
        own_lines: list[ChatLine] = []
        for line, parent in f.sent:
            target = by_session.get(parent) if parent else None
            if target is None and parent is None and parent_conv is None:
                own_lines.append(line)
            elif target is not None:
                routed.setdefault(target.key, []).append(line)
        for step, parent in f.truncations:
            tline = ChatLine(step.start, "truncated", "", describe_truncated(step), calls=(step,))
            target = by_session.get(parent) if parent else None
            if target is None and parent is None and parent_conv is None:
                own_lines.append(tline)
            elif target is not None:
                routed.setdefault(target.key, []).append(tline)
        if not f.sent and f.posted and f.final_reply:
            # Older transcripts: a direct post of the answer, without its text.
            answer = " ".join(f.final_reply.split())
            for at in f.posted:
                line = ChatLine(at, "bot", "", answer)
                if parent_conv is not None:
                    routed.setdefault(parent_conv.key, []).append(line)
                else:
                    own_lines.append(line)
        if parent_conv is not None:
            parent_conv.children.append(f)
            # A subagent's own subagents belong to the same conversation (parents start first).
            by_session.setdefault(f.session_id, parent_conv)
            continue
        if f.parent_session_id:
            # Its `!ask` is outside the window.
            continue
        conv = Conversation(
            key=f.session_id, channel_id=f.channel_id, channel_name=f.channel_name,
            owner=f.caller, owner_id=f.caller_user_id, start=f.started - f.queue_wait_s,
        )
        conv.children.append(f)
        by_session.setdefault(f.session_id, conv)
        command = "!aiaudit " if f.trigger == "audit" else ""
        conv.lines.append(ChatLine(conv.start, "question", f.caller, command + f.question, f.channel_name))
        conv.lines.extend(own_lines)
        convs[conv.key] = conv
    live_ids = live.live_ids()
    for conv in convs.values():
        if conv.sessions:
            _ask_lines(conv)
        conv.lines.extend(routed.get(conv.key, ()))
        conv.lines.sort(key=lambda line: line.at)
        conv.channels = _channels_of(conv)
        _add_tool_runs(conv, starts)
        conv.running = bool(conv.session_ids & live_ids)
        conv.jobs = [
            job for job in live.jobs
            if any(r.parent_session_id and r.parent_session_id in conv.session_ids for r in job.requesters)
            or job.session_id in conv.session_ids
        ]
        if conv.jobs:
            conv.running = True
        last_file = conv.sessions[-1] if conv.sessions else conv.children[-1]
        conv.turn_started = last_file.started
        if conv.running:
            conv.outcome = "running"
        elif last_file.finished is None:
            conv.outcome = "stopped"
        else:
            answered = last_file.final_reply or any(line.role == "bot" and line.at >= last_file.started for line in conv.lines)
            conv.outcome = last_file.outcome or ("answered" if answered else "no reply")
    return sorted(convs.values(), key=lambda c: c.start, reverse=True)


def _channels_of(conv: Conversation) -> list[str]:
    """Every channel `conv` was in, in the order it got there (each turn's own channel too)."""
    seen: dict[str, None] = {}
    for f in conv.sessions or conv.children[:1]:
        if f.channel_name:
            seen.setdefault(f.channel_name.lstrip("#").lower(), None)
    for line in conv.lines:
        if line.channel:
            seen.setdefault(line.channel.lstrip("#").lower(), None)
    return list(seen)


def _ask_lines(conv: Conversation) -> None:
    for i, f in enumerate(conv.sessions):
        conv.lines.append(ChatLine(
            f.started, "question" if i == 0 else "follow_up", f.caller, f.question, f.channel_name,
        ))
        conv.lines.extend(f.steers)
        conv.lines.extend(ChatLine(c.start, "writer", "", describe_writer(c), calls=(c,)) for c in f.writes)
        conv.lines.extend(
            ChatLine(c.start, "truncated", "", describe_truncated(c), calls=(c,))
            for c, _parent in f.truncations
        )
        if f.sent:
            conv.lines.extend(line for line, _parent in f.sent)
        else:
            conv.lines.extend(f.updates)
            if f.final_reply and f.finished is not None:
                conv.lines.append(ChatLine(f.finished, "bot", "", f.final_reply, f.channel_name))


def _add_tool_runs(conv: Conversation, starts: dict[str, float]) -> None:
    """Puts one `tools` line before each chat line that follows tool calls.

    The calls are the orchestrator's, or for a standalone audit its own (kept when
    parsed with `steps=True`).
    """
    sources = conv.sessions or conv.children[:1]
    calls = sorted(
        (c for f in sources for c in f.calls if c.tool not in SKIPPED_TOOLS),
        key=lambda c: c.start,
    )
    if not calls:
        return
    titles: dict[str, str] = {}
    for f in sources:
        titles.update(f.task_titles)
    out: list[ChatLine] = []
    run: list[ToolCall] = []
    i = 0
    for line in conv.lines:
        while i < len(calls) and calls[i].start < line.at:
            run.append(calls[i])
            i += 1
        if run:
            out.append(ChatLine(run[0].start, "tools", "", describe_run(run, titles, starts), calls=tuple(run)))
            run = []
        out.append(line)
    run = calls[i:]
    if run:
        out.append(ChatLine(run[0].start, "tools", "", describe_run(run, titles, starts), calls=tuple(run)))
    conv.lines = out


# Describing tool calls


def _flat(text: Any) -> str:
    return " ".join(str(text or "").split())


def _short(text: Any, limit: int = DETAIL_CHARS) -> str:
    flat = _flat(text)
    if len(flat) <= limit:
        return flat
    cut = flat[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" .,;:-") + "…"


def _q(text: Any) -> str | None:
    short = _short(text)
    return f'"{short}"' if short else None


def _humanize(path_or_slug: Any) -> str:
    stem = str(path_or_slug or "").rsplit("/", 1)[-1]
    if stem.endswith(".md"):
        stem = stem[:-3]
    words = stem.replace("-", " ").replace("_", " ").strip()
    return words[:1].upper() + words[1:]


def _list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if value is None or value == "":
        return []
    return [value]


@dataclass(frozen=True)
class ToolDescription:
    """How one tool reads in the paste.

    `past`/`present` take the joined details at `{}`; `bare_past`/`bare_present`
    are for a call with none. `plural_*` are used when there is more than one detail.
    """

    past: str
    present: str
    bare_past: str | None = None
    bare_present: str | None = None
    plural_past: str | None = None
    plural_present: str | None = None
    details: Callable[[dict[str, Any]], list[str]] = lambda _args: []


def _query(args: dict[str, Any]) -> list[str]:
    q = _q(args.get("query"))
    return [q] if q else []


def _key(name: str) -> Callable[[dict[str, Any]], list[str]]:
    def details(args: dict[str, Any]) -> list[str]:
        q = _q(args.get(name))
        return [q] if q else []
    return details


def _widget_name(args: dict[str, Any]) -> list[str]:
    q = _q(args.get("title")) or _q(args.get("id"))
    return [q] if q else []


def _note_titles(args: dict[str, Any]) -> list[str]:
    return [f'"{_short(_humanize(p))}"' for p in _list(args.get("paths") or args.get("path")) if p]


def _wiki_pages(args: dict[str, Any]) -> list[str]:
    return [f'"{_short(_humanize(p))}"' for p in _list(args.get("page") or args.get("pages") or args.get("slug")) if p]


def _commands(args: dict[str, Any]) -> list[str]:
    return [f"!{str(c).lstrip('!')}" for c in _list(args.get("commands") or args.get("command")) if c]


def _memory_ids(args: dict[str, Any]) -> list[str]:
    return [f"#{i}" for i in _list(args.get("ids") or args.get("id")) if str(i).strip()]


def _memory_update(args: dict[str, Any]) -> list[str]:
    if args.get("id") is None:
        return []
    topic = _q(args.get("topic"))
    return [f"#{args['id']}" + (f" ({topic})" if topic else "")]


def _user_pref_delete(args: dict[str, Any]) -> list[str]:
    if args.get("id") is not None and str(args["id"]).strip():
        return [f"#{str(args['id']).lstrip('#')}"]
    key = _q(args.get("key"))
    return [key] if key else []


def _chat_range(args: dict[str, Any]) -> list[str]:
    since, until = _epoch(args.get("since")), _epoch(args.get("until"))
    if since is None:
        return []
    return [f"{clock(since)} to {clock(until)}" if until is not None else f"{clock(since)} on"]


TOOL_DESCRIPTIONS: dict[str, ToolDescription] = {
    "kb_search": ToolDescription("Searched notes for {}", "Searching notes for {}", "Searched notes", "Searching notes", details=_query),
    "kb_read": ToolDescription(
        "Read the note {}", "Reading the note {}", "Read notes", "Reading notes",
        plural_past="Read the notes {}", plural_present="Reading the notes {}", details=_note_titles,
    ),
    "wiki_search": ToolDescription(
        "Searched the wiki for {}", "Searching the wiki for {}", "Searched the wiki", "Searching the wiki", details=_query,
    ),
    "wiki_read": ToolDescription(
        "Read the wiki page {}", "Reading the wiki page {}", "Read the wiki", "Reading the wiki",
        plural_past="Read the wiki pages {}", plural_present="Reading the wiki pages {}", details=_wiki_pages,
    ),
    "bot_help_search": ToolDescription(
        "Searched the bot's commands for {}", "Searching the bot's commands for {}",
        "Searched the bot's commands", "Searching the bot's commands", details=_query,
    ),
    "bot_help_read": ToolDescription(
        "Read the help for {}", "Reading the help for {}", "Read the bot's help", "Reading the bot's help",
        details=_commands,
    ),
    "memory_search": ToolDescription(
        "Searched stream memories for {}", "Searching stream memories for {}",
        "Searched stream memories", "Searching stream memories", details=_query,
    ),
    "memory_read": ToolDescription(
        "Read memory {}", "Reading memory {}", "Read stream memories", "Reading stream memories",
        plural_past="Read memories {}", plural_present="Reading memories {}", details=_memory_ids,
    ),
    "memory_save": ToolDescription(
        "Saved a memory: {}", "Saving a memory: {}", "Saved a memory", "Saving a memory",
        plural_past="Saved memories: {}", plural_present="Saving memories: {}", details=_key("topic"),
    ),
    "memory_update": ToolDescription(
        "Updated memory {}", "Updating memory {}", "Updated a memory", "Updating a memory",
        plural_past="Updated memories {}", plural_present="Updating memories {}", details=_memory_update,
    ),
    "memory_delete": ToolDescription(
        "Deleted memory {}", "Deleting memory {}", "Deleted a memory", "Deleting a memory",
        plural_past="Deleted memories {}", plural_present="Deleting memories {}", details=_memory_ids,
    ),
    "user_pref_set": ToolDescription(
        "Saved a preference: {}", "Saving a preference: {}", "Saved a preference", "Saving a preference",
        plural_past="Saved preferences: {}", plural_present="Saving preferences: {}", details=_key("key"),
    ),
    "user_pref_delete": ToolDescription(
        "Deleted a preference {}", "Deleting a preference {}", "Deleted a preference", "Deleting a preference",
        plural_past="Deleted preferences {}", plural_present="Deleting preferences {}", details=_user_pref_delete,
    ),
    "user_pref_delete:all": ToolDescription("Deleted all saved preferences", "Deleting all saved preferences"),
    "session_list": ToolDescription(
        "Looked through earlier conversations for {}", "Looking through earlier conversations for {}",
        "Looked through earlier conversations", "Looking through earlier conversations", details=_query,
    ),
    "session_read": ToolDescription(
        "Read the {} conversation", "Reading the {} conversation",
        "Read an earlier conversation", "Reading an earlier conversation",
        plural_past="Read the {} conversations", plural_present="Reading the {} conversations",
    ),
    "chat_log": ToolDescription(
        "Read chat from {}", "Reading chat from {}", "Read the chat log", "Reading the chat log", details=_chat_range,
    ),
    "query_live_data": ToolDescription(
        "Looked up live data: {}", "Looking up live data: {}", "Looked up live data", "Looking up live data",
        details=_key("question"),
    ),
    "delegate_task:data": ToolDescription(
        "Started a live-data lookup: {}", "Starting a live-data lookup: {}",
        "Started a live-data lookup", "Starting a live-data lookup",
        plural_past="Started live-data lookups: {}", plural_present="Starting live-data lookups: {}",
        details=_key("title"),
    ),
    "delegate_task:researcher": ToolDescription(
        "Started a code check: {}", "Starting a code check: {}", "Started a code check", "Starting a code check",
        plural_past="Started code checks: {}", plural_present="Starting code checks: {}", details=_key("title"),
    ),
    "delegate_task:audit": ToolDescription(
        "Started an audit: {}", "Starting an audit: {}", "Started an audit", "Starting an audit",
        plural_past="Started audits: {}", plural_present="Starting audits: {}", details=_key("title"),
    ),
    "request_deep_research": ToolDescription(
        "Started a code check: {}", "Starting a code check: {}", "Started a code check", "Starting a code check",
        plural_past="Started code checks: {}", plural_present="Starting code checks: {}", details=_key("topic"),
    ),
    "request_knowledge_audit": ToolDescription(
        "Started a knowledge audit: {}", "Starting a knowledge audit: {}",
        "Started a knowledge audit", "Starting a knowledge audit", details=_key("topic"),
    ),
    "task_wait": ToolDescription("Waited for {}", "Waiting for {}", "Waited for a background task", "Waiting for a background task"),
    "task_status": ToolDescription("Checked on {}", "Checking on {}", "Checked on a background task", "Checking on a background task"),
    "task_message": ToolDescription(
        "Sent a follow-up to {}", "Sending a follow-up to {}",
        "Sent a follow-up to a background task", "Sending a follow-up to a background task",
    ),
    "task_cancel": ToolDescription("Cancelled {}", "Cancelling {}", "Cancelled a background task", "Cancelling a background task"),
    "cancel_pending_task": ToolDescription(
        "Cancelled {}", "Cancelling {}", "Cancelled a background task", "Cancelling a background task",
    ),
    # A background task ending: `subagent_complete` events, not tool calls.
    "task_done:researcher": ToolDescription(
        "Finished the code check {}", "Finishing the code check {}", "Finished a code check", "Finishing a code check",
        plural_past="Finished the code checks {}", plural_present="Finishing the code checks {}",
    ),
    "task_done:audit": ToolDescription(
        "Finished the audit {}", "Finishing the audit {}", "Finished an audit", "Finishing an audit",
        plural_past="Finished the audits {}", plural_present="Finishing the audits {}",
    ),
    "task_done:data": ToolDescription(
        "Finished the live-data lookup {}", "Finishing the live-data lookup {}",
        "Finished a live-data lookup", "Finishing a live-data lookup",
        plural_past="Finished the live-data lookups {}", plural_present="Finishing the live-data lookups {}",
    ),
    "task_done": ToolDescription(
        "Finished {}", "Finishing {}", "Finished a background task", "Finishing a background task",
    ),
    "task_stopped": ToolDescription(
        "Stopped {}", "Stopping {}", "Stopped a background task", "Stopping a background task",
    ),
    "document:read": ToolDescription("Read the document", "Reading the document"),
    "document:write": ToolDescription(
        "Wrote the document {}", "Writing the document {}", "Wrote the document", "Writing the document",
        details=_key("title"),
    ),
    "document:edit": ToolDescription(
        "Edited the document {}", "Editing the document {}", "Edited the document", "Editing the document",
        details=_key("title"),
    ),
    "document:append": ToolDescription("Added to the document", "Adding to the document"),
    "document:clear": ToolDescription("Cleared the document", "Clearing the document"),
    "document:publish": ToolDescription(
        "Published the document {}", "Publishing the document {}", "Published the document", "Publishing the document",
        details=_key("title"),
    ),
    "document": ToolDescription("Worked on the document", "Working on the document"),
    "document_widget:write": ToolDescription(
        "Built widget {}", "Building widget {}", "Built a widget", "Building a widget", details=_widget_name,
    ),
    "document_widget:edit": ToolDescription(
        "Updated widget {}", "Updating widget {}", "Updated a widget", "Updating a widget", details=_widget_name,
    ),
    "document_widget:read": ToolDescription("Checked document widgets", "Checking document widgets"),
    "document_widget:remove": ToolDescription(
        "Deleted widget {}", "Deleting widget {}", "Deleted a widget", "Deleting a widget",
        details=_widget_name,
    ),
    "document_widget": ToolDescription("Updated document widgets", "Updating document widgets"),
    "create_paste": ToolDescription(
        "Made a paste: {}", "Making a paste: {}", "Made a paste", "Making a paste",
        plural_past="Made pastes: {}", plural_present="Making pastes: {}", details=_key("title"),
    ),
    "compute": ToolDescription("Ran a calculation", "Running a calculation"),
    "eval_math": ToolDescription("Ran a calculation", "Running a calculation"),
    "get_current_time": ToolDescription("Checked the time", "Checking the time"),
    "leave_feedback": ToolDescription("Left feedback for the developers", "Leaving feedback for the developers"),
}

# Tools whose `task_id` names a background task started earlier in the thread.
_TASK_TOOLS = frozenset({
    "task_wait", "task_status", "task_message", "task_cancel", "cancel_pending_task", "task_done", "task_stopped",
})
# The argument `parse_session_file` adds to a task call: its task's title, from the same turn.
TASK_TITLE_ARG = "_task_title"


def _description_key(call: ToolCall) -> str:
    if call.tool == "delegate_task":
        agent = str(call.arguments.get("agent") or "data")
        return f"delegate_task:{agent}" if f"delegate_task:{agent}" in TOOL_DESCRIPTIONS else "delegate_task:data"
    if call.tool in ("document", "document_widget"):
        action = str(call.arguments.get("action") or "")
        key = f"{call.tool}:{action}"
        return key if key in TOOL_DESCRIPTIONS else call.tool
    if call.tool == "user_pref_delete" and call.arguments.get("clear_all"):
        return "user_pref_delete:all"
    if call.tool == "task_done":
        key = f"task_done:{call.arguments.get('agent') or ''}"
        return key if key in TOOL_DESCRIPTIONS else "task_done"
    return call.tool


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


@dataclass
class _Group:
    key: str
    running: bool
    calls: int = 0
    failed: int = 0
    details: list[str] = field(default_factory=list)


def describe_run(calls: list[ToolCall], task_titles: dict[str, str], starts: dict[str, float]) -> str:
    """One run of orchestrator tool calls as a sentence, like "Searched notes for "x", read the wiki page "Y"".

    Calls with the same description merge into one phrase, in the order they first
    appear. A call still running reads in the present tense and ends in "…".
    """
    groups: list[_Group] = []
    by_key: dict[tuple[str, bool], _Group] = {}
    started_here: set[str] = set()
    for call in calls:
        key = _description_key(call)
        details = _call_details(call, key, task_titles, starts, started_here)
        if call.tool == "delegate_task" and call.task_id:
            started_here.add(call.task_id)
        group = by_key.get((key, call.running))
        if group is None:
            group = _Group(key, call.running)
            by_key[(key, call.running)] = group
            groups.append(group)
        group.calls += 1
        group.failed += int(call.failed)
        for detail in details:
            if detail not in group.details:
                group.details.append(detail)
    phrases = [_phrase(group) for group in groups]
    if phrases:
        phrases[0] = phrases[0][:1].upper() + phrases[0][1:]
    out = ""
    for i, phrase in enumerate(phrases):
        candidate = phrase if not out else f"{out}, {phrase}"
        rest = len(phrases) - i
        if out and len(candidate) > MAX_RUN_CHARS:
            return f"{out} and {rest} more action{'s' if rest != 1 else ''}"
        out = candidate
    return out


def _call_details(
    call: ToolCall, key: str, task_titles: dict[str, str], starts: dict[str, float], started_here: set[str],
) -> list[str]:
    if call.tool in _TASK_TOOLS:
        task_id = str(call.arguments.get("task_id") or "")
        if task_id and task_id in started_here and call.tool == "task_wait":
            return ["it"]
        title = call.arguments.get(TASK_TITLE_ARG) or task_titles.get(task_id)
        return [f'"{_short(title)}"'] if title else []
    if call.tool == "session_read":
        start = starts.get(str(call.arguments.get("session_id") or ""))
        return [clock(start)] if start is not None else []
    desc = TOOL_DESCRIPTIONS.get(key)
    if desc is None:
        return []
    try:
        return desc.details(call.arguments)
    except Exception:
        return []


def _phrase(group: _Group) -> str:
    desc = TOOL_DESCRIPTIONS.get(group.key)
    notes: list[str] = []
    if desc is None:
        name = group.key.split(":", 1)[0]
        text = f"Using {name}" if group.running else f"Used {name}"
        if group.calls > 1:
            notes.append(f"{group.calls} times")
    elif not group.details:
        text = (desc.bare_present or desc.present) if group.running else (desc.bare_past or desc.past)
        text = text.replace(" {}", "").replace("{}", "")
        if group.calls > 1:
            notes.append(f"{group.calls} times")
    else:
        details = group.details
        if len(details) > 1:
            template = (desc.plural_present or desc.present) if group.running else (desc.plural_past or desc.past)
        else:
            template = desc.present if group.running else desc.past
        if len(details) > 3:
            text = template.format(", ".join(details[:3]) + ", …")
            notes.append(f"{len(details)} times")
        else:
            text = template.format(_join(details))
    if group.running:
        text += "…"
    if group.failed:
        notes.append("failed" if group.failed == group.calls else f"{group.failed} failed")
    if notes:
        text += f" ({', '.join(notes)})"
    return text[:1].lower() + text[1:]


# Rendering


def _plain(text: str) -> str:
    return " ".join(str(text or "").replace(INVISIBLE, "").split())


def md_line_text(text: str) -> str:
    """Chat text for the paste: escaped Markdown with clickable links."""
    clean = _plain(text)
    out: list[str] = []
    pos = 0
    for m in _URL_RE.finditer(clean):
        out.append(md_escape(clean[pos:m.start()]))
        url = m.group(0).rstrip(").,;")
        out.append(f"<{url}>")
        pos = m.start() + len(url)
    out.append(md_escape(clean[pos:]))
    return "".join(out)


def channel_tag(channel: str) -> str:
    """`#name`."""
    return "#" + channel.lstrip("#").lower()


def conversation_heading(conv: Conversation, now: float) -> str:
    span = (now - conv.start) if conv.running else (conv.last - conv.start)
    where = f" · {md_escape(', '.join(channel_tag(c) for c in conv.channels))}" if conv.channels else ""
    return (
        f"### {clock(conv.start)} · {md_escape(conv.owner or 'someone')}{where} · "
        f"{span_text(span)} · {conv.outcome}"
    )


def render_conversation(conv: Conversation, now: float, *, live_links: bool = True) -> str:
    """One conversation in Markdown, with a link to its page on the site (unless `live_links` is off).

    A running conversation's link says `Live:`, a finished one's `Page:`.
    """
    lines = [conversation_heading(conv, now), ""]
    url = live_url(conv.key) if live_links else None
    if url:
        lines += [f"{'Live' if conv.running else 'Page'}: <{url}>", ""]
    for line in conv.lines:
        if line.role in ("writer", "truncated"):
            # The site shows writer and truncated-backup steps; the paste keeps to chat and tool runs.
            continue
        stamp = f"`{clock(line.at, seconds=True)}`"
        # A conversation that moved between channels labels each chat line with its channel.
        if conv.spans_channels and line.role != "tools" and line.channel:
            stamp += f" {md_escape('[' + channel_tag(line.channel) + ']')}"
        if line.role == "tools":
            lines.append(f"- {stamp} ⚙ {md_escape(line.text)}")
        elif line.role == "bot":
            lines.append(f"- {stamp} **bot:** {md_line_text(AI_PREFIX + line.text)}")
        elif line.role == "follow_up":
            lines.append(f"- {stamp} **{md_escape(line.who)}** (follow-up): {md_line_text(line.text)}")
        else:
            lines.append(f"- {stamp} **{md_escape(line.who)}:** {md_line_text(line.text)}")
    return "\n".join(lines) + "\n"


def matches_search(conv: Conversation, needle: str | None) -> bool:
    clean = _flat(needle).lower()
    if not clean:
        return True
    return any(
        clean in _plain(line.text).lower()
        for line in conv.lines
        if line.role not in ("writer", "truncated")
    )


def select(
    convs: Iterable[Conversation], scope: Scope, *, since_s: float, now: float, search: str | None = None,
) -> list[Conversation]:
    """The conversations in `scope` with a line in the last `since_s` seconds (running ones always)."""
    cutoff = now - since_s
    return [
        c for c in convs
        if scope.matches(c) and (c.running or c.last >= cutoff) and matches_search(c, search)
    ]


def scope_label(scope: Scope, viewer_login: str) -> str:
    if scope.everyone:
        return "All conversations"
    if scope.login and scope.login.lower() == viewer_login.lower():
        return "Your conversations"
    return f"{scope.login}'s conversations"


def render_paste(
    convs: list[Conversation],
    *,
    since: SinceResult,
    now: float,
    label: str,
    search: str | None = None,
    char_cap: int = PASTE_CHAR_CAP,
) -> tuple[str, str]:
    """The paste of `convs` (newest first, grouped by UTC day), from every channel: its title and Markdown."""
    start = now - since.seconds
    window = f"{day_label(start)} {clock(start)} – {day_label(now)} {clock(now)} (UTC)"
    title = f"!ask conversations: {last_range_text(since.seconds)}, {window}"
    head = [f"# {md_escape(title)}", "", md_escape(label) + (f" · search: \"{md_escape(_flat(search))}\"" if _flat(search) else ""), ""]
    if since.clamped:
        head += ["Only the last 7 days are kept.", ""]
    body: list[str] = []
    size = sum(len(x) + 1 for x in head)
    current_day: str | None = None
    left_out = 0
    for i, conv in enumerate(convs):
        day = _utc(conv.start).strftime("%A, ") + day_label(conv.start)
        chunk = ""
        if day != current_day:
            chunk += f"## {day}\n\n"
        chunk += render_conversation(conv, now) + "\n"
        if size + len(chunk) > char_cap and body:
            left_out = len(convs) - i
            break
        body.append(chunk)
        size += len(chunk)
        current_day = day
    if left_out:
        body.append(
            f"{left_out:,} older conversation{'s' if left_out != 1 else ''} omitted due to the size limit. "
            "Narrow the results with --since, @user, or --search.\n"
        )
    return title, "\n".join(head) + "\n" + "".join(body)


def single_title(conv: Conversation) -> str:
    """`!ask conversation: Dec 6 14:32 (UTC), alice`."""
    return f"!ask conversation: {day_label(conv.start)} {clock(conv.start)} (UTC), {conv.owner}"


def render_single(conv: Conversation, now: float, *, live_links: bool = True) -> tuple[str, str]:
    """The `!aisession` paste. The site shows the same conversation, without the link to itself."""
    title = single_title(conv)
    return title, f"# {md_escape(title)}\n\n{render_conversation(conv, now, live_links=live_links)}"


# Running status


def research_estimate(files: Iterable[SessionFile], now: float) -> float | None:
    """Median seconds a research or audit session took over the last 7 days, or None."""
    durations = [
        f.duration_s for f in files
        if f.trigger in ("research", "audit") and f.duration_s and f.started >= now - MAX_LOOKBACK_S
    ]
    return statistics.median(durations) if durations else None


def _usually(estimate: float | None) -> str:
    if not estimate:
        return ""
    return f" (usually about {max(1, round(estimate / 60))} min)"


def job_status(job: LiveJob, now: float, estimate: float | None) -> str:
    what = "audit" if job.mode == "audit" else "code check"
    if job.position > 0:
        return f"{what} queued, {ordinal(job.position)}"
    ran = now - (job.started_at or job.enqueued_at)
    return f"{what} running {span_text(ran)}{_usually(estimate)}"


def conversation_status(conv: Conversation, now: float, estimate: float | None) -> str:
    """`running 1m40s`, plus each live code check: `code check running 50s (usually about 2 min)`."""
    parts = [f"running {span_text(now - conv.turn_started)}"]
    parts += [job_status(job, now, estimate) for job in conv.jobs]
    return ", ".join(parts)


@dataclass(frozen=True)
class RunningItem:
    """One entry of `!aisessions`' "Running now:" line. `link` is the live link, never shortened."""

    lead: str
    question: str
    status: str
    link: str | None = None

    def text(self, question_chars: int) -> str:
        """The entry without its link, with the question cut to `question_chars` (0 leaves it out)."""
        q = _short(self.question, question_chars) if question_chars else ""
        return f'{self.lead}"{q}" {self.status}' if q else f"{self.lead}{self.status}"


RUNNING_PREFIX = "Running now: "
QUESTION_STEPS = (40, 25, 15, 0)


def running_line(
    items: list[RunningItem], room: int, *, clean: Callable[[str], str] = lambda text: text,
) -> str | None:
    """The "Running now:" line in `room` UTF-16 units, or None if not even one entry fits.

    Links are never cut: questions get shorter first, then whole entries go,
    counted as "+N more". `clean` makes each entry's text safe for chat (links
    are added after it).
    """
    for keep in range(len(items), 0, -1):
        more = len(items) - keep
        for chars in QUESTION_STEPS:
            parts = [clean(item.text(chars)) + (f" {item.link}" if item.link else "") for item in items[:keep]]
            text = RUNNING_PREFIX + ", ".join(parts) + (f", +{more} more" if more else "")
            if utf16_len(text) <= room:
                return text
    return None


def queued_standalone(live: LiveState, scope: Scope, convs: list[Conversation]) -> list[LiveJob]:
    """Queued jobs in `scope` with no conversation on disk yet (an `!aiaudit` waiting in line)."""
    known = {job.session_id for c in convs for job in c.jobs}
    out = []
    for job in live.jobs:
        if job.session_id in known or job.position == 0:
            continue
        if any(
            not r.parent_session_id and scope.owns(r.user_id, r.login)
            for r in job.requesters
        ):
            out.append(job)
    return out


# Pastes


class PasteCache:
    """Paste URLs by content, so the same transcript isn't uploaded twice (LRU)."""

    def __init__(self, upload: Callable[[str, str], Awaitable[str | None]], *, size: int = PASTE_CACHE_SIZE):
        self._upload = upload
        self._size = size
        self._urls: OrderedDict[str, str] = OrderedDict()
        self._lock = threading.Lock()

    async def url(self, title: str, markdown: str) -> str | None:
        key = hashlib.sha256(f"{title}\n{markdown}".encode()).hexdigest()
        with self._lock:
            url = self._urls.get(key)
            if url is not None:
                self._urls.move_to_end(key)
                return url
        url = await self._upload(title, markdown)
        if url:
            with self._lock:
                self._urls[key] = url
                while len(self._urls) > self._size:
                    self._urls.popitem(last=False)
        return url


def find_by_time(convs: Iterable[Conversation], when: WhenQuery) -> list[Conversation]:
    """The conversations that started at `when`, on the newest day that has one (or the given day)."""
    convs = list(convs)
    if when.last:
        return convs[:1]
    hits = []
    for c in convs:
        dt = _utc(c.start)
        if (dt.hour, dt.minute) != (when.hour, when.minute):
            continue
        if when.second is not None and dt.second != when.second:
            continue
        if when.month is not None and (dt.month, dt.day) != (when.month, when.day):
            continue
        hits.append(c)
    if not hits:
        return []
    newest_day = max(_utc(c.start).date() for c in hits)
    return [c for c in hits if _utc(c.start).date() == newest_day]
