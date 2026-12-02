"""Plain data types shared by the AI help agents."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable, Literal

ResearchStatus = Literal["queued", "already_in_progress", "cooldown", "budget_exhausted", "busy", "disabled"]
SourceRepoName = Literal["ravenfall_legacy", "ravennest", "ravenbot", "channelbot_docs"]


@dataclass(frozen=True)
class AskContext:
    """Trusted facts about who asked and where, kept apart from the question text.

    Attributes:
        caller_username: The asker's Twitch login.
        caller_user_id: The asker's Twitch user id.
        caller_role: The asker's highest bot role, e.g. "user" or "moderator".
        channel_name: The Twitch channel the question was asked in.
        channel_id: That channel's id.
        is_managed_town: Whether the channel is one of the bot's Ravenfall towns.
        message_id: The chat message id, so follow-ups can reply to it.
        is_trusted: Whether the caller is allowed to add, edit, or delete bot memories.
    """

    caller_username: str
    caller_user_id: str
    caller_role: str
    channel_name: str
    channel_id: str
    is_managed_town: bool
    message_id: str | None = None
    is_trusted: bool = False

    def as_metadata(self) -> dict[str, Any]:
        """The fields the agents see, without the message id."""
        return {
            "caller_username": self.caller_username,
            "caller_user_id": self.caller_user_id,
            "caller_role": self.caller_role,
            "is_trusted": self.is_trusted,
            "channel_name": self.channel_name,
            "is_managed_town": self.is_managed_town,
        }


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


@dataclass(frozen=True)
class Completion:
    """One chat completion: the text, any tool calls, and the raw assistant message."""

    content: str
    tool_calls: tuple[ToolCall, ...]
    message: dict[str, Any]
    usage: Usage = field(default_factory=Usage)
    finish_reason: str | None = None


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
    """Someone waiting on a research job, and how to ping them."""

    context: AskContext
    question: str
    send: Callable[[str], Awaitable[None]] | None = None
    parent_session_id: str | None = None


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
