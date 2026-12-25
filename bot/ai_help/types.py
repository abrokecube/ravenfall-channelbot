"""Plain data types shared by the AI help agents."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable, Literal

from bot.config import KICK, TWITCH

ResearchStatus = Literal["queued", "already_in_progress", "cooldown", "budget_exhausted", "busy", "disabled"]
SourceRepoName = Literal["ravenfall_legacy", "ravennest", "ravenbot", "channelbot_docs"]
SteerStatus = Literal["steered", "closing", "limit_reached"]
SessionRouteStatus = Literal["new", "resumed", "steered", "limit_reached", "session_limit_reached"]
MODERATOR_ROLES = frozenset({"moderator", "admin", "bot_admin"})


@dataclass(frozen=True)
class AskContext:
    """Trusted facts about who asked and where, kept apart from the question text.

    Attributes:
        caller_username: The asker's login on `platform`.
        caller_user_id: The asker's user id (bot/identity.py), negative for a Kick user without a linked Twitch login.
        caller_role: The asker's highest bot role, e.g. "user" or "moderator".
        channel_name: The channel the question was asked in.
        channel_id: That channel's id.
        is_managed_town: Whether the channel is one of the bot's Ravenfall towns.
        message_id: The chat message id, so follow-ups can reply to it.
        is_trusted: Whether the caller is allowed to add, edit, or delete bot memories.
        platform: Whose chat it was asked in.
        player_name: On Kick, the caller's player in the town, None while it isn't known or they aren't
            playing. On Twitch it's their login.
    """

    caller_username: str
    caller_user_id: str
    caller_role: str
    channel_name: str
    channel_id: str
    is_managed_town: bool
    message_id: str | None = None
    is_trusted: bool = False
    platform: str = TWITCH
    player_name: str | None = None

    @property
    def channel_key(self) -> str:
        """The channel's id, or its name when there's no id."""
        return str(self.channel_id or self.channel_name)

    def as_metadata(self) -> dict[str, Any]:
        """The fields the agents see, without the message id.

        The prompts are written for Twitch, so on Kick `chat` says what's different.
        """
        fields = {
            "caller_username": self.caller_username,
            "caller_user_id": self.caller_user_id,
            "caller_role": self.caller_role,
            "is_trusted": self.is_trusted,
            "channel_name": self.channel_name,
            "is_managed_town": self.is_managed_town,
        }
        if self.platform == KICK:
            fields["chat"] = self._kick_note()
        return fields

    def _kick_note(self) -> str:
        player = (
            f"The caller's player in this town is {self.player_name}."
            if self.player_name else
            "The caller isn't playing in this town, or it isn't known yet which player they are."
        )
        return (
            "This chat is on Kick, not Twitch. Where your instructions say Twitch, read Kick: messages are "
            f"plain text of at most 500 characters there too. {player} A Kick name isn't a name in the game: a "
            f"player called {self.caller_username} can be somebody else, so use the player's name for the "
            "caller's live state. Names in Kick chat aren't Twitch logins either."
        )


@dataclass(frozen=True)
class ToolCall:
    """One tool call the model asked for."""

    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""


@dataclass(frozen=True)
class Usage:
    """Token counts for one or more completions."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            self.prompt_tokens + other.prompt_tokens,
            self.completion_tokens + other.completion_tokens,
            self.cached_tokens + other.cached_tokens,
        )

    @property
    def cache_hit_pct(self) -> float | None:
        """The cached share of the prompt tokens in percent (1 decimal), or None without prompt tokens."""
        if self.prompt_tokens <= 0:
            return None
        return round(100 * self.cached_tokens / self.prompt_tokens, 1)

    def as_telemetry(self) -> dict[str, Any]:
        """The token counts and cache hit share, as transcript event fields."""
        return {
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "completion_tokens": self.completion_tokens,
            "cache_hit_pct": self.cache_hit_pct,
        }


@dataclass(frozen=True)
class Completion:
    """One chat completion: the text, any tool calls, and the raw assistant message."""

    content: str
    tool_calls: tuple[ToolCall, ...]
    message: dict[str, Any]
    usage: Usage = field(default_factory=Usage)
    finish_reason: str | None = None
    # The chain entry that answered (`go/glm-5.1#low`), set by `OpenCodeClient`.
    model: str | None = None
    # Seconds to the first streamed token, the whole request, and output tokens per
    # second after the first token (None when not streamed or too short to measure).
    ttft_s: float | None = None
    duration_s: float | None = None
    tps: float | None = None
    # Characters of streamed text, reasoning and tool arguments, for calibrating the
    # characters-per-token estimate.
    output_chars: int = 0


@dataclass
class Tool:
    """A function the model may call.

    Attributes:
        name: The tool's name.
        description: What it does, for the model.
        parameters: A JSON schema for its arguments.
        handler: The coroutine that runs it with the parsed arguments as keywords.
    """

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Awaitable[Any]]

    def schema(self) -> dict[str, Any]:
        """The OpenAI-style tool definition."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass
class Note:
    """A Markdown note in the knowledge base.

    Attributes:
        path: Its path from the KB root, with forward slashes.
        meta: Its frontmatter.
        body: The Markdown after the frontmatter.
    """

    path: str
    meta: dict[str, Any]
    body: str

    @property
    def title(self) -> str:
        return str(self.meta.get("title") or self.path)

    @property
    def summary(self) -> str:
        return str(self.meta.get("summary") or "")

    @property
    def stale(self) -> bool:
        return bool(self.meta.get("stale"))

    @property
    def locked(self) -> bool:
        return bool(self.meta.get("locked"))

    @property
    def sources(self) -> list[str]:
        sources = self.meta.get("sources") or []
        return [str(s) for s in sources] if isinstance(sources, list) else []


@dataclass(frozen=True)
class SearchHit:
    """A KB search result."""

    path: str
    title: str
    summary: str
    score: float
    stale: bool


@dataclass(frozen=True)
class WriteResult:
    """What a KB write did."""

    path: str
    commit_sha: str | None
    created: bool


@dataclass(frozen=True)
class ResearchTicket:
    """The answer to a deep research request."""

    status: ResearchStatus
    job_id: str | None = None
    position: int | None = None
    retry_after_s: int | None = None

    def as_dict(self) -> dict[str, Any]:
        queued = self.status in ("queued", "already_in_progress")
        out: dict[str, Any] = {"status": self.status, "queued": queued}
        if self.position is not None:
            out["position"] = self.position
        if self.retry_after_s is not None:
            out["retry_after_s"] = self.retry_after_s
        if not queued:
            reasons = {
                "cooldown": f"per-user cooldown (try again in {self.retry_after_s}s)" if self.retry_after_s else "per-user cooldown",
                "budget_exhausted": f"lookup budget exhausted (try again in {self.retry_after_s}s)" if self.retry_after_s else "lookup budget exhausted",
                "busy": "lookup queue is full",
                "disabled": "deep code lookup is disabled",
            }
            why = reasons.get(self.status, self.status)
            out["message"] = (
                f"NOT queued ({why}). Do NOT tell the user you are looking into it or will follow up; "
                "answer from your notes if you can, or mention the cooldown/limit plainly."
            )
        return out


@dataclass
class Requester:
    """Someone waiting on a research job, and how to ping them.

    `on_job` is called with the `ResearchJob` the request started or joined, before
    a worker can pick up a new one. It runs under the queue's lock: it may only
    touch the job, never call the queue or take a lock of its own.
    """

    context: AskContext
    question: str
    send: Callable[[str], Awaitable[None]] | None = None
    parent_session_id: str | None = None
    on_job: Callable[[Any], None] | None = field(default=None, repr=False, compare=False)


def channel_changed(before: AskContext, after: AskContext) -> bool:
    """Whether `after` was asked in a different channel than `before`."""
    if before.channel_id and after.channel_id:
        return str(before.channel_id) != str(after.channel_id)
    return before.channel_name.lower() != after.channel_name.lower()


@dataclass(frozen=True)
class SteerMessage:
    """One follow-up or clarification steered into an active `!ask` session.

    Attributes:
        text: The caller's untrusted text.
        message_id: Its Twitch message id, if any.
        received_at: Monotonic time it arrived.
        note: A trusted note from the bot that goes with it (the conversation
            moved to another channel), or None.
    """

    text: str
    message_id: str | None = None
    received_at: float = 0.0
    note: str | None = None


@dataclass(frozen=True)
class ActiveSessionSummary:
    """Read-only snapshot of an active `!ask` session for the session router.

    Attributes:
        session_id: Short unique identifier for the session.
        initial_question: The chatter's original question that opened the session.
        steered_messages: Earlier follow-ups already steered into this session, oldest first.
        age_seconds: Seconds elapsed since the session started.
        can_steer: Whether this session can still accept another steer message.
        state: `"working"`, `"waiting_for_children"` (parked waiting on subagents),
            or `"finished"` (a saved thread that answered and can be resumed; its
            age is the time since its latest reply).
        active_children: Compact descriptions of this session's live subagents.
        last_reply: For a finished thread, the start of its latest reply.
        channel_name: The channel the session was last active in.
    """

    session_id: str
    initial_question: str
    steered_messages: tuple[str, ...] = ()
    age_seconds: float = 0.0
    can_steer: bool = True
    state: str = "working"
    active_children: tuple[str, ...] = ()
    last_reply: str = ""
    channel_name: str = ""


@dataclass(frozen=True)
class RouteDecision:
    """Decision returned by the session router for an incoming `!ask`.

    Attributes:
        action: `"steer"` (inject into an active session), `"resume"` (continue a
            finished thread that is still within the follow-up window), or
            `"new_session"` (open an independent session).
        target_session_id: The active `session_id` to steer, or the saved thread id
            to resume.
        reason: Brief explanation from the router or fallback path.
        fallback: True if the decision came from a fallback rather than a parsed model reply.
        usage: The router completion's token use (with its prompt cache hits), or None
            when no router request answered.
    """

    action: Literal["steer", "resume", "new_session"]
    target_session_id: str | None = None
    reason: str = ""
    fallback: bool = False
    usage: Usage | None = None

    def usage_fields(self) -> dict[str, Any]:
        """The router's token use as `router_*` transcript event fields (empty without usage)."""
        if self.usage is None:
            return {}
        return {f"router_{k}": v for k, v in self.usage.as_telemetry().items()}


class AskSession:
    """Thread-safe steering state for one active `!ask` session.

    Args:
        ctx: Initial trusted context for the caller.
        initial_question: The original question that opened this session.
        session_id: Optional short unique session identifier (auto-generated if omitted).
        reply_fn: Coroutine that replies to the caller's latest message, if available.
        max_steers: Maximum number of steering messages accepted in one session.

    Attributes:
        thread_id: The `!ask` thread this session belongs to: its own `session_id`
            for a new thread, or the resumed thread's id.
        resume_thread_id: The saved thread this session resumes, or None.
        turn: The thread's turn number (1 for a new thread).
    """

    def __init__(
        self,
        ctx: AskContext,
        *,
        initial_question: str = "",
        session_id: str | None = None,
        reply_fn: Callable[[str], Awaitable[None]] | None = None,
        max_steers: int = 3,
    ):
        self.initial_ctx = ctx
        # The newest message's context: a follow-up from another channel moves the session there.
        self._latest_ctx = ctx
        self.initial_question = initial_question
        self.session_id = session_id or uuid.uuid4().hex[:8]
        self.started_at = time.monotonic()
        self.max_steers = max(0, int(max_steers))
        self._lock = threading.Lock()
        self._inbox: deque[SteerMessage] = deque()
        self._steered_texts: list[str] = []
        self._closing = False
        self.steer_count = 0
        self.latest_message_id: str | None = ctx.message_id
        self.transcript: Any = None
        self._pending_chat: list[dict[str, Any]] = []
        self.latest_reply_fn: Callable[[str], Awaitable[None]] | None = self.recorded(reply_fn)
        # Set by the orchestrator: whether a code check (researcher or audit child) is live.
        self.research_live: Callable[[], bool] | None = None
        # Whether this turn already pointed the chatter to `!aisessions`.
        self.research_hint_sent = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._steer_event: asyncio.Event | None = None
        self.state: Literal["working", "waiting_for_children"] = "working"
        self.children_provider: Callable[[], tuple[str, ...]] | None = None
        self.thread_id: str = self.session_id
        self.resume_thread_id: str | None = None
        self.turn: int = 1

    def snapshot_summary(self) -> ActiveSessionSummary | None:
        """Return a snapshot for session routing, or None if the session is closing."""
        with self._lock:
            if self._closing:
                return None
            children: tuple[str, ...] = ()
            if self.children_provider is not None:
                try:
                    children = tuple(self.children_provider())
                except Exception:
                    children = ()
            return ActiveSessionSummary(
                session_id=self.session_id,
                initial_question=self.initial_question,
                steered_messages=tuple(self._steered_texts),
                age_seconds=max(0.0, time.monotonic() - self.started_at),
                can_steer=self.steer_count < self.max_steers,
                state=self.state,
                active_children=children,
                channel_name=self._latest_ctx.channel_name,
            )

    def bind_loop(self) -> None:
        """Bind the steering event to the currently running event loop."""
        loop = asyncio.get_running_loop()
        with self._lock:
            self._loop = loop
            self._steer_event = asyncio.Event()
            if self._inbox:
                self._steer_event.set()

    def steer(
        self,
        text: str,
        *,
        message_id: str | None = None,
        reply_fn: Callable[[str], Awaitable[None]] | None = None,
        ctx: AskContext | None = None,
        note: str | None = None,
    ) -> SteerStatus:
        """Queue a steering message into this session if it is still open.

        Args:
            text: The caller's new follow-up/clarification text.
            message_id: Twitch message id of the new `!ask`, if any.
            reply_fn: Reply coroutine for the new message, if any.
            ctx: The new message's context. One from another channel moves the
                session there: its updates and answer go to that channel.
            note: A trusted note delivered with the steer, or None.

        Returns:
            `"steered"`, `"closing"`, or `"limit_reached"`.
        """
        with self._lock:
            if self._closing:
                return "closing"
            if self.steer_count >= self.max_steers:
                return "limit_reached"
            self._inbox.append(SteerMessage(
                text=text, message_id=message_id, received_at=time.monotonic(), note=note,
            ))
            self._steered_texts.append(text)
            self.steer_count += 1
            if ctx is not None:
                self._latest_ctx = ctx
            if message_id is not None:
                self.latest_message_id = message_id
            if reply_fn is not None:
                self.latest_reply_fn = self.recorded(reply_fn)
            loop = self._loop
            event = self._steer_event
        if loop is not None and event is not None and not loop.is_closed():
            try:
                if asyncio.get_running_loop() is loop:
                    event.set()
                else:
                    __ = loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                __ = loop.call_soon_threadsafe(event.set)
        return "steered"

    def has_pending_steer(self) -> bool:
        """Return True if at least one undelivered steer message is waiting."""
        with self._lock:
            return bool(self._inbox)

    def drain_steers(self) -> list[SteerMessage]:
        """Drain and return all waiting steer messages."""
        with self._lock:
            items = list(self._inbox)
            self._inbox.clear()
            event = self._steer_event
            if event is not None:
                event.clear()
            return items

    async def wait_for_steer(self) -> None:
        """Suspend until a steering message arrives."""
        with self._lock:
            event = self._steer_event
            if self._inbox:
                return
        if event is None:
            self.bind_loop()
            with self._lock:
                event = self._steer_event
                if self._inbox:
                    return
        assert event is not None
        __ = await event.wait()

    def latest_context(self) -> AskContext:
        """Return the newest message's caller context (its channel and message id)."""
        with self._lock:
            msg_id = self.latest_message_id
            ctx = self._latest_ctx
        if msg_id == ctx.message_id:
            return ctx
        return replace(ctx, message_id=msg_id)

    # Chat lines sent for this session

    def record_chat(self, text: str) -> None:
        """Records one chat line sent for this session as a `chat_sent` transcript event.

        Lines sent before the transcript exists (the "Thinking..." line) wait here
        with their send time until `attach_transcript()`.
        """
        if not text:
            return
        record = {"text": text, "at": datetime.now(UTC).isoformat()}
        with self._lock:
            # Lines go to the newest message's channel; the paste labels a line sent
            # after a follow-up from another channel moved the session.
            if self._latest_ctx is not self.initial_ctx and channel_changed(self.initial_ctx, self._latest_ctx):
                record["channel"] = self._latest_ctx.channel_name
            transcript = self.transcript
            if transcript is None:
                self._pending_chat.append(record)
                return
        transcript.event("chat_sent", **record)

    def attach_transcript(self, transcript: Any) -> None:
        """Sets this turn's transcript and writes the chat lines sent before it existed."""
        with self._lock:
            self.transcript = transcript
            pending, self._pending_chat = self._pending_chat, []
        for record in pending:
            transcript.event("chat_sent", **record)

    def recorded(
        self, send_fn: Callable[[str], Awaitable[None]] | None,
    ) -> Callable[[str], Awaitable[None]] | None:
        """`send_fn`, also recording each line it sends with `record_chat()`.

        The wrapper is marked `records_chat`, so a caller wrapping it again
        (the cog's `_recording`) doesn't record the line twice.
        """
        if send_fn is None or getattr(send_fn, "records_chat", False):
            return send_fn

        async def send(text: str) -> None:
            await send_fn(text)
            self.record_chat(text)

        send.records_chat = True  # type: ignore[attr-defined]
        return send

    def latest_reply(self) -> Callable[[str], Awaitable[None]] | None:
        """Return the reply callable for the caller's newest message."""
        with self._lock:
            return self.latest_reply_fn

    def steered_texts(self) -> list[str]:
        """Return a copy of every follow-up steered into this session, oldest first."""
        with self._lock:
            return list(self._steered_texts)

    def combined_question(self, initial_question: str) -> str:
        """Combine the initial question with any steered follow-ups for background research."""
        with self._lock:
            steers = list(self._steered_texts)
        if not steers:
            return initial_question
        return f"{initial_question} | Follow-up: {'; '.join(steers)}"

    def close(self) -> None:
        """Mark the session closing so future `!ask` messages start a new session."""
        with self._lock:
            self._closing = True


def make_time_tool(clock: Callable[[], datetime] | None = None) -> Tool:
    """Build a read-only ``get_current_time`` tool returning UTC and local time.

    Args:
        clock: Optional callable returning an aware ``datetime`` (replaceable in tests).

    Returns:
        A ``Tool`` instance ready to pass into ``run_agent_loop``.
    """
    async def get_current_time() -> dict[str, Any]:
        now_local = clock() if clock is not None else datetime.now().astimezone()
        now_utc = now_local.astimezone(UTC)
        return {
            "utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "local": now_local.isoformat(timespec="seconds"),
            "local_tz": now_local.tzname() or "",
            "weekday_utc": now_utc.strftime("%A"),
            "unix": int(now_utc.timestamp()),
        }

    return Tool(
        "get_current_time",
        "Get the current date and time in UTC and the bot's local timezone (use for time questions, durations, or memory expirations).",
        {"type": "object", "properties": {}},
        get_current_time,
    )
