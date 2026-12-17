"""OpenCode Go and Zen clients (OpenAI-compatible chat completions with tool calling) and the agent loop.

A model names its provider: `go/<model>` or `zen/<model>`, optionally followed by
`#<reasoning_effort>`. A model setting may list several, comma-separated: a fallback
chain that `OpenCodeClient` tries in order, never using a model that isn't listed.
Both providers use the same API key.

Requests stream (server-sent events) so a slow provider shows quickly: each request
must send its first token within `StreamPolicy.first_token_s`, never go `stall_s`
without one, and finish within `total_s`. Tokens per second are estimated as the
stream arrives; a stream that stays below the agent's `min_tps` is cut off when the
next model of its chain is likely faster. A model that timed out, stalled, failed, or
averages below `min_tps` is skipped for a while (`ModelHealth`), then probed.

Requests go through `get_session()`, which keeps one aiohttp session per event loop:
commands run on twitchAPI's loops, the researcher and sync worker on the main one.

On the last model of a chain (or a single model), short-term rate limits (HTTP 429
without a long-term quota message), overloads, 5xx responses, timeouts, stalls and
connection errors are retried with exponential backoff up to 5 total attempts before
failing; earlier models fail over instead. Long-term quota errors (HTTP 429 mentioning
quota/usage/weekly limits or asking to wait >120s, 402/403 mentioning quota, or
exhausted 429 retries) open that provider's circuit breaker for five minutes, so Go
running out of its allowance doesn't stop Zen models, or the other way round.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any

import aiohttp

from bot.ai_help.compaction import (
    CHARS_PER_TOKEN,
    NO_TOOLS_ERROR,
    CompactionTrigger,
    ContextTracker,
    estimate_tokens,
)
from bot.ai_help.errors import AiClientError, AiUnavailableError, ProviderError, QuotaExceededError
from bot.ai_help.transcript import AGENT_NOTE_MAX_CHARS, CURRENT_TOOL_CALL, ToolCallScope, Transcript
from bot.ai_help.types import Completion, Tool, ToolCall, Usage
from bot.clients.session import get_session

logger = logging.getLogger(__name__)

QUOTA_BACKOFF_SECONDS = 300
LONG_WAIT_SECONDS = 120.0
DEFAULT_MAX_ATTEMPTS = 5
RATE_LIMIT_BACKOFF: tuple[float, ...] = (5.0, 10.0, 20.0, 40.0, 60.0)
LIMIT_TYPES = frozenset({"provider.free-limit", "provider.limit"})
RATE_LIMIT_TYPES = frozenset({
    "http.429",
    "rate_limit",
    "rate_limit_error",
    "rate_limit_exceeded",
    "overloaded",
    "overloaded_error",
})
REFUSED_STATUS = frozenset({401, 403, 404, 410})
MAX_TOOL_RESULT_CHARS = 12_000
SESSION_HEADER = "x-opencode-session"
_STEER_FENCE = re.compile(r"<{3,}|>{3,}")
FINAL_TURN_PROMPT = (
    "You have used all your tool calls. Do not call any more tools. "
    "Write your final answer now from what you already have."
)
OVERFLOW_PASTE_PROMPT = (
    "Your previous reply was too long for Twitch chat, so the full details are at {url}. Do not call any tools. "
    "Write one short, plain-spoken headline sentence (under 200 characters, including {url}) giving "
    "the bottom line and pointing to {url}. Plain text only, no Markdown, no parenthetical lists, "
    "never starting with '/' or '.', and don't @mention anyone."
)
OVERFLOW_DOCUMENT_PROMPT = (
    "Your previous reply is too long for Twitch chat (hard limit: 1-2 short plain-text messages, "
    "under 500 characters total, no Markdown). First try rewriting it as a tighter plain-text chat "
    "reply (no tool calls): lead with the direct answer and drop filler, repetition, and unasked "
    "caveats. Only if the answer genuinely needs a table, long list, formula breakdown, or "
    "multi-step walkthrough that cannot be shortened without losing essential detail, call "
    "`document` with action='write' (clear descriptive title, clean Markdown, blank line before "
    "lists and tables, plain player-friendly language, no raw HTML) and then reply with plain text "
    "only: one short headline sentence (under 200 characters) plus {{document_url}}."
)


class ToolError(Exception):
    """A tool refused its arguments. The message goes back to the model."""


class CircuitBreaker:
    """Blocks every request for a while after a quota error. Safe across threads and loops."""

    def __init__(self):
        self._lock = threading.Lock()
        self._open_until = 0.0

    def trip(self, seconds: float = QUOTA_BACKOFF_SECONDS) -> None:
        with self._lock:
            self._open_until = max(self._open_until, time.monotonic() + seconds)

    def retry_after(self) -> float:
        """Seconds until requests are allowed again, 0 if they are now."""
        with self._lock:
            return max(0.0, self._open_until - time.monotonic())

    def reset(self) -> None:
        with self._lock:
            self._open_until = 0.0


def _parse_tool_calls(message: dict[str, Any]) -> tuple[ToolCall, ...]:
    calls = []
    for i, raw in enumerate(message.get("tool_calls") or []):
        function = raw.get("function") or {}
        raw_args = function.get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            if not isinstance(args, dict):
                args = {}
        except (json.JSONDecodeError, TypeError, ValueError):
            args = {"__invalid_json__": raw_args}
        calls.append(ToolCall(
            id=str(raw.get("id") or f"call_{i}"),
            name=str(function.get("name") or ""),
            arguments=args,
            raw_arguments=raw_args if isinstance(raw_args, str) else json.dumps(raw_args),
        ))
    return tuple(calls)


def _parse_usage(raw: dict[str, Any] | None) -> Usage:
    """Reads a completion's `usage`, finding cached tokens wherever the provider puts them.

    OpenAI-style providers use `prompt_tokens_details.cached_tokens`, DeepSeek
    `prompt_cache_hit_tokens`, and Anthropic-style ones `cache_read_input_tokens`.
    """
    if not raw:
        return Usage()
    details = raw.get("prompt_tokens_details")
    if not isinstance(details, dict):
        details = {}
    cached = (
        details.get("cached_tokens")
        or raw.get("cached_tokens")
        or raw.get("prompt_cache_hit_tokens")
        or raw.get("cache_read_input_tokens")
        or 0
    )
    return Usage(
        prompt_tokens=int(raw.get("prompt_tokens") or 0),
        completion_tokens=int(raw.get("completion_tokens") or 0),
        cached_tokens=int(cached),
    )


def record_completion(
    transcript: Transcript | None,
    *,
    agent: str,
    model: str,
    usage: Usage,
    tools: list[Tool] | None,
    tool_choice: str | None,
    session_id: str | None,
    count_step: bool = True,
    completion: Completion | None = None,
) -> None:
    """Adds a completion's tokens to the session totals and records its `llm_usage` event.

    Args:
        transcript: The session transcript; nothing happens when None.
        agent: The agent that made the request.
        model: The model id.
        usage: The completion's token counts.
        tools: The tools the request offered.
        tool_choice: The tool choice the request asked for (`"auto"` when None and
            tools were offered, as `ProviderClient.complete` sends it).
        session_id: The cache session id sent with the request.
        count_step: Whether the completion is a step of the main agent.
        completion: The completion, for the model that answered and its timing.
    """
    if transcript is None:
        return
    transcript.add_usage(usage, count_step=count_step)
    transcript.llm_usage(
        agent, (completion.model if completion is not None else None) or model, usage,
        tool_choice=(tool_choice or "auto") if tools else None,
        session_id=session_id,
        **completion_timing(completion),
    )


def completion_timing(completion: Completion | None) -> dict[str, Any]:
    """A completion's first-token time, duration and TPS, as `llm_usage` fields (only the known ones)."""
    if completion is None:
        return {}
    fields = {"ttft_s": completion.ttft_s, "duration_s": completion.duration_s, "tps": completion.tps}
    return {k: round(v, 2 if k != "tps" else 1) for k, v in fields.items() if v is not None}


PROVIDERS = ("go", "zen")
PROVIDER_BASE_URLS = {
    "go": "https://opencode.ai/zen/go/v1",
    "zen": "https://opencode.ai/zen/v1",
}


def split_provider(model: str) -> tuple[str, str]:
    """Split the provider off a model spec.

    Args:
        model: A model spec like `go/glm-5.1#low` or `zen/kimi-k2.5`.

    Returns:
        A tuple of `(provider, rest)`, where `rest` keeps any `#<effort>` suffix.

    Raises:
        ValueError: The spec names no provider, or one that isn't in `PROVIDERS`.
    """
    provider, sep, rest = model.strip().partition("/")
    if not sep or not rest.strip():
        raise ValueError(f"{model!r} needs a {' or '.join(p + '/' for p in PROVIDERS)} prefix")
    provider = provider.strip().lower()
    if provider not in PROVIDERS:
        raise ValueError(f"{model!r} has unknown provider {provider!r}")
    return provider, rest.strip()


def split_model_spec(model: str) -> tuple[str, str | None]:
    """Split an optional `<model>#<reasoning_effort>` specifier.

    Args:
        model: Model id, optionally suffixed with `#<effort>` (e.g. `deepseek-v4-pro#high`).

    Returns:
        A tuple of `(model_name, reasoning_effort)` where `reasoning_effort` is None if omitted.
    """
    name, sep, effort = model.partition("#")
    effort = effort.strip() if sep else ""
    return name.strip(), (effort or None)


def _parse_error_payload(body: str) -> tuple[dict[str, Any] | None, str, str]:
    """Extract the structured error object, message, and type from an error response body.

    Args:
        body: Raw HTTP response text.

    Returns:
        A tuple of `(error_dict_or_none, message, error_type)`.
    """
    try:
        data = json.loads(body) if body.strip() else {}
    except ValueError:
        data = {}
    err_obj = data.get("error") if isinstance(data, dict) else None
    if isinstance(err_obj, dict):
        msg = str(err_obj.get("message") or err_obj or body.strip())
        etype = str(err_obj.get("type") or "")
        return err_obj, msg, etype
    return None, str(err_obj or body.strip()), ""


def _parse_retry_after(headers: Mapping[str, str], error_obj: dict[str, Any] | None = None) -> float:
    """Parse a retry delay in seconds from response headers or error JSON.

    Args:
        headers: HTTP response headers (case-insensitive mapping).
        error_obj: Parsed `error` object from the JSON body, if any.

    Returns:
        Seconds to wait before retrying, or `0.0` if none was provided.
    """
    if isinstance(error_obj, dict) and error_obj.get("retryAfterMs"):
        try:
            return max(0.0, float(error_obj["retryAfterMs"]) / 1000.0)
        except (TypeError, ValueError):
            pass
    raw = headers.get("retry-after") or headers.get("x-ratelimit-reset-after") or ""
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 0.0


def _looks_like_quota_limit(text: str) -> bool:
    """Check whether an error message describes a long-term quota or usage limit."""
    low = text.lower()
    return any(phrase in low for phrase in ("weekly limit", "usage limit", "hit your limit", "quota", "allowance"))


def _is_hard_quota_error(status: int, body: str, error_type: str, message: str, retry_after: float) -> bool:
    """Return True when the provider refused for a long-term quota/allowance limit."""
    if error_type in LIMIT_TYPES:
        return True
    if status == 429:
        return (
            _looks_like_quota_limit(message)
            or _looks_like_quota_limit(body)
            or retry_after > LONG_WAIT_SECONDS
        )
    if status in (402, 403):
        lowered = body.lower()
        return any(word in lowered for word in ("quota", "limit", "allowance", "usage"))
    return False


def _is_rate_limited(status: int, error_type: str, message: str, retry_after: float) -> bool:
    """Return True when the error is a short-term rate limit or overload."""
    low = message.lower()
    return (
        status in (429, 529)
        or error_type in RATE_LIMIT_TYPES
        or (0.0 < retry_after <= LONG_WAIT_SECONDS)
        or "rate limit" in low
        or "overloaded" in low
    )


@dataclass(frozen=True)
class StreamPolicy:
    """How long one request may take and how slow its stream may get.

    Attributes:
        first_token_s: Seconds from sending the request to the first streamed token
            (content, reasoning or a tool call; a role-only chunk or a keep-alive
            doesn't count).
        stall_s: Seconds allowed between two chunks that carry tokens.
        total_s: Seconds the whole request may take.
        min_tps: Output tokens per second below which a stream is slow (0 turns the
            check off).
        tps_window_s: The rolling window TPS is measured over, from the first token.
        slow_grace_s: How long the rolling TPS must stay below `min_tps` before the
            stream is cut off.
        max_sunk_s: A stream that has run longer than this since its first token is
            left to finish rather than cut off.
        fallback_speedup: The next model's average TPS must be at least this many
            times the slow stream's rate (or unknown) for a cut-off.
    """

    first_token_s: float = 20.0
    stall_s: float = 20.0
    total_s: float = 300.0
    min_tps: float = 40.0
    tps_window_s: float = 10.0
    slow_grace_s: float = 8.0
    max_sunk_s: float = 60.0
    fallback_speedup: float = 1.5

    def capped(self, total: float | None) -> StreamPolicy:
        """This policy with every timer capped at `total` seconds (a caller's `request_timeout`)."""
        if not total:
            return self
        return replace(
            self, total_s=total, first_token_s=min(self.first_token_s, total), stall_s=min(self.stall_s, total),
        )


EVENT_STREAM = "text/event-stream"
CONNECT_TIMEOUT_SECONDS = 10.0
# A completion's TPS is only measured when it streamed this many tokens over at least
# this many seconds; shorter ones say little about the provider's speed.
MIN_TPS_TOKENS = 40
MIN_TPS_SECONDS = 1.0
# Assistant messages carry the model that wrote them under this key. It is never sent:
# `_prepare_messages` removes it, and the reasoning of a different model with it.
MODEL_TAG = "_model"


def _prepare_messages(messages: list[dict[str, Any]], served: str) -> list[dict[str, Any]]:
    """The messages as they go on the wire to `served` (a model name without provider or effort).

    Drops `MODEL_TAG`, and `reasoning_content` written by a different model, which
    some providers reject. Untagged messages pass through untouched, and so does a
    single-model conversation's reasoning, so the prompt cache prefix doesn't change.
    """
    out = messages
    for i, message in enumerate(messages):
        if MODEL_TAG not in message:
            continue
        if out is messages:
            out = list(messages)
        clean = dict(message)
        if clean.pop(MODEL_TAG) != served:
            clean.pop("reasoning_content", None)
        out[i] = clean
    return out


class _Transient(Exception):
    """A failure the same provider might not repeat: retried in place, or failed over."""

    def __init__(
        self, kind: str, message: str, *, status: int | None = None, rate_limited: bool = False,
        retry_after: float = 0.0, reason: str | None = None,
    ):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status
        self.rate_limited = rate_limited
        self.retry_after = retry_after
        self.reason = reason or message


class _TpsMeter:
    """Output tokens per second over a rolling window, estimated from characters as they stream."""

    def __init__(self, window_s: float, chars_per_token: float):
        self.window_s = window_s
        self.chars_per_token = max(0.5, chars_per_token)
        self.first_at: float | None = None
        self.total_chars = 0
        self._samples: deque[tuple[float, int]] = deque()

    def add(self, now: float, chars: int) -> None:
        if self.first_at is None:
            self.first_at = now
        self.total_chars += chars
        self._samples.append((now, chars))

    def rate(self, now: float) -> float | None:
        """Tokens per second over the last window, or None until a full window has passed."""
        if self.first_at is None or self.window_s <= 0 or now - self.first_at < self.window_s:
            return None
        start = now - self.window_s
        while self._samples and self._samples[0][0] < start:
            self._samples.popleft()
        chars = sum(c for _t, c in self._samples)
        return chars / self.chars_per_token / self.window_s


class _StreamAccumulator:
    """Rebuilds one chat completion from its server-sent event chunks."""

    def __init__(self):
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.tool_calls: dict[int, dict[str, Any]] = {}
        self.finish_reason: str | None = None
        self.usage: dict[str, Any] | None = None
        self.error: Any = None
        self.done = False
        self.chars = 0
        self._pending: list[bytes] = []

    def feed_line(self, line: bytes) -> int:
        """Takes one line of the event stream. Returns the token characters it carried."""
        if not line.strip():
            return self._dispatch(force=True)
        if line.startswith(b":"):
            return 0
        if line.startswith(b"data:"):
            self._pending.append(line[5:].strip())
            return self._dispatch(force=False)
        return 0  # event:, id:, retry:

    def flush(self) -> int:
        """Dispatches an event left without its closing blank line."""
        return self._dispatch(force=True)

    def _dispatch(self, *, force: bool) -> int:
        if not self._pending:
            return 0
        data = b"\n".join(self._pending)
        if data == b"[DONE]":
            self._pending.clear()
            self.done = True
            return 0
        try:
            chunk = json.loads(data)
        except ValueError:
            if force:
                logger.warning("Skipping an unreadable stream event: %r", data[:200])
                self._pending.clear()
            return 0
        self._pending.clear()
        return self.add(chunk) if isinstance(chunk, dict) else 0

    def add(self, chunk: dict[str, Any]) -> int:
        """Adds one parsed chunk. Returns the characters of text, reasoning and tool arguments in it."""
        if chunk.get("error"):
            self.error = chunk["error"]
            return 0
        if isinstance(chunk.get("usage"), dict):
            self.usage = chunk["usage"]
        chars = 0
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or choice.get("message") or {}
            content = delta.get("content")
            if isinstance(content, list):
                content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
            if isinstance(content, str) and content:
                self.content.append(content)
                chars += len(content)
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                self.reasoning.append(reasoning)
                chars += len(reasoning)
            for i, raw in enumerate(delta.get("tool_calls") or []):
                if not isinstance(raw, dict):
                    continue
                index = raw.get("index")
                index = index if isinstance(index, int) else i
                slot = self.tool_calls.setdefault(
                    index, {"id": None, "function": {"name": "", "arguments": ""}},
                )
                if raw.get("id"):
                    slot["id"] = raw["id"]
                function = raw.get("function") or {}
                name = function.get("name")
                if name and name != slot["function"]["name"]:
                    slot["function"]["name"] += name
                    chars += len(name)
                args = function.get("arguments")
                if args is not None and not isinstance(args, str):
                    args = json.dumps(args)
                if args:
                    slot["function"]["arguments"] += args
                    chars += len(args)
            if choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]
        self.chars += chars
        return chars

    def message(self) -> dict[str, Any]:
        """The assistant message, in the shape a non-streamed response has."""
        message: dict[str, Any] = {"role": "assistant", "content": "".join(self.content) or None}
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": slot["id"] or f"call_{i}",
                    "type": "function",
                    "function": {
                        "name": slot["function"]["name"],
                        "arguments": slot["function"]["arguments"] or "{}",
                    },
                }
                for i, slot in enumerate(self.tool_calls[index] for index in sorted(self.tool_calls))
            ]
        if self.reasoning:
            message["reasoning_content"] = "".join(self.reasoning)
        return message


def _completion_from_message(
    message: dict[str, Any],
    *,
    usage: dict[str, Any] | None,
    finish_reason: str | None,
    tag: str,
) -> Completion:
    """A `Completion` from a raw assistant message, with a clean copy for the history tagged with `tag`."""
    content = message.get("content") or ""
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    tool_calls = _parse_tool_calls(message)
    clean: dict[str, Any] = {"role": "assistant", "content": content or None}
    if message.get("tool_calls"):
        clean["tool_calls"] = message["tool_calls"]
    if message.get("reasoning_content"):
        clean["reasoning_content"] = message["reasoning_content"]
    clean[MODEL_TAG] = tag
    return Completion(
        content=content,
        tool_calls=tool_calls,
        message=clean,
        usage=_parse_usage(usage),
        finish_reason=finish_reason,
    )


class ProviderClient:
    """Async client for one OpenCode provider's chat completions endpoint (Go or Zen).

    Takes model ids without the provider prefix. `OpenCodeClient` adds the routing
    and the fallbacks between models.

    Args:
        api_key: The OpenCode API key.
        base_url: The endpoint up to `/v1`.
        user_agent: The User-Agent sent with every request.
        breaker: This provider's quota circuit breaker.
        request_timeout: Every timer's seconds when no policy is passed.
        max_retries: Retries after a retryable failure (default 4 -> 5 total attempts).
        retry_backoff: Base seconds before the first retry for non-rate-limit errors; doubles after each.
        rate_limit_backoff: Backoff schedule in seconds for short-term rate limits/overloads.
        sleep: Async sleep callable, replaceable in tests.
        name: The provider's name in logs and errors.
        stream: Whether requests stream unless told otherwise.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str,
        user_agent: str,
        *,
        breaker: CircuitBreaker | None = None,
        request_timeout: float = 300,
        max_retries: int = DEFAULT_MAX_ATTEMPTS - 1,
        retry_backoff: float = 2.0,
        rate_limit_backoff: tuple[float, ...] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        name: str = "OpenCode",
        stream: bool = True,
    ):
        self.name = name
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent
        self.breaker = breaker or CircuitBreaker()
        self.request_timeout = request_timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.stream = stream
        self._sleep = sleep
        self.rate_limit_backoff = (
            rate_limit_backoff
            if rate_limit_backoff is not None
            else (() if retry_backoff <= 0 and sleep is asyncio.sleep else RATE_LIMIT_BACKOFF)
        )

    def _headers(self, session_id: str | None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": self.user_agent,
            "Content-Type": "application/json",
        }
        if session_id:
            headers[SESSION_HEADER] = session_id
        return headers

    def _retry_wait(self, attempt: int, *, rate_limited: bool, retry_after: float = 0.0) -> float:
        """Compute the delay in seconds before the next retry attempt.

        Args:
            attempt: Zero-based index of the failed attempt.
            rate_limited: Whether the failure was a short-term rate limit or overload.
            retry_after: Provider-supplied delay in seconds, if any.

        Returns:
            Seconds to wait before retrying.
        """
        if retry_after > 0:
            wait = min(LONG_WAIT_SECONDS, retry_after)
        elif rate_limited:
            wait = (
                self.rate_limit_backoff[min(attempt, len(self.rate_limit_backoff) - 1)]
                if self.rate_limit_backoff else 0.0
            )
        else:
            wait = min(self.retry_backoff * (2 ** attempt), 30.0) if self.retry_backoff > 0 else 0.0
        if wait > 0 and self._sleep is asyncio.sleep:
            wait = min(LONG_WAIT_SECONDS, wait + random.uniform(0.0, min(3.0, wait * 0.25)))
        return wait

    def _http_failure(self, status: int, body: str, headers: Mapping[str, str]) -> Exception:
        """Classifies an error response: the exception to raise, or a `_Transient` to retry or fail over."""
        err_obj, msg, etype = _parse_error_payload(body)
        retry_after = _parse_retry_after(headers, err_obj)
        if _is_hard_quota_error(status, body, etype, msg, retry_after):
            self.breaker.trip(max(QUOTA_BACKOFF_SECONDS, retry_after))
            return QuotaExceededError(f"HTTP {status}: {body[:200]}")
        if status in REFUSED_STATUS or "deprecated" in etype.lower():
            return ProviderError(f"HTTP {status}: {body[:300]}", "refused")
        rate_limited = _is_rate_limited(status, etype, msg, retry_after)
        if rate_limited or status >= 500 or status == 408:
            kind = "rate_limited" if status == 429 else ("overloaded" if rate_limited else "http_5xx")
            return _Transient(
                kind, f"HTTP {status}: {body[:200]}", status=status, rate_limited=rate_limited,
                retry_after=retry_after, reason=f"HTTP {status}: {etype or msg[:120]}",
            )
        return ProviderError(f"HTTP {status}: {body[:300]}", "bad_request")

    async def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[Tool] | None = None,
        tool_choice: str | None = None,
        session_id: str | None = None,
        request_timeout: float | None = None,
        max_retries: int | None = None,
        on_retry: Callable[[int, int, float, str], None] | None = None,
        policy: StreamPolicy | None = None,
        stream: bool | None = None,
        failover: bool = False,
        chars_per_token: float = CHARS_PER_TOKEN,
        should_cut: Callable[[float], bool] | None = None,
    ) -> Completion:
        """Runs one chat completion, streamed unless turned off, retrying transient errors.

        Args:
            model: The model id.
            messages: The conversation so far.
            tools: Tools the model may call, or None for a plain answer.
            tool_choice: Overrides `"auto"` when `tools` are supplied (e.g. `"none"`).
            session_id: A stable id per session, for routing and prompt caching.
            request_timeout: Caps every timer of the policy at this many seconds.
            max_retries: Overrides the per-request retry count.
            on_retry: Optional callback `(attempt, max_attempts, wait_s, reason)` invoked before sleeping.
            policy: The timers and TPS limit. When None, every timer is the client's `request_timeout`.
            stream: Overrides the client's streaming default.
            failover: Another model is waiting in the chain. Timeouts, stalls, connection
                and server errors raise `ProviderError` at once instead of retrying here;
                only one short rate-limit wait is retried in place.
            chars_per_token: The model's characters per token, for estimating TPS.
            should_cut: Asked with the rolling TPS once a stream has stayed slow; True
                cuts it off with a `slow_tps` `ProviderError`. None never cuts off.

        Returns:
            The completion.

        Raises:
            AiUnavailableError: The circuit breaker is open.
            QuotaExceededError: The provider refused for quota or exhausted rate-limit retries.
            ProviderError: The request failed (see its `kind`).
            AiClientError: Anything else went wrong after the retries.
        """
        if policy is None:
            policy = StreamPolicy(
                first_token_s=self.request_timeout, stall_s=self.request_timeout, total_s=self.request_timeout,
            )
        policy = policy.capped(request_timeout)
        streaming = self.stream if stream is None else stream
        model_name, reasoning_effort = split_model_spec(model)
        payload: dict[str, Any] = {"model": model_name, "messages": _prepare_messages(messages, model_name)}
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort
        if tools:
            payload["tools"] = [tool.schema() for tool in tools]
            payload["tool_choice"] = tool_choice or "auto"
        if streaming:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        retries = self.max_retries if max_retries is None else max_retries
        max_attempts = retries + 1
        in_place_left = 1
        last_error: Exception | None = None
        for attempt in range(max_attempts):
            wait = self.breaker.retry_after()
            if wait > 0:
                raise AiUnavailableError(f"AI help is cooling down for {int(wait)}s")
            try:
                return await self._attempt(
                    payload, session_id, policy, streaming, chars_per_token, should_cut, model_name,
                )
            except _Transient as t:
                last_error = t
                delay = self._retry_wait(attempt, rate_limited=t.rate_limited, retry_after=t.retry_after)
                retry_here = attempt < retries
                if failover:
                    retry_here = (
                        retry_here and t.kind == "rate_limited" and in_place_left > 0
                        and delay <= policy.first_token_s
                    )
                    in_place_left -= 1
                if retry_here:
                    logger.warning(
                        "%s request failed (attempt %d/%d): %s; retrying in %.1fs",
                        self.name, attempt + 1, max_attempts, t.reason, delay,
                    )
                    if on_retry is not None:
                        on_retry(attempt + 1, max_attempts, delay, t.reason)
                    if delay > 0:
                        await self._sleep(delay)
                    continue
                if t.status == 429:
                    if retries > 0 and not failover:
                        self.breaker.trip()
                    raise QuotaExceededError(t.message) from t
                raise ProviderError(t.message, t.kind) from t
        raise AiClientError(f"{self.name} request failed: {last_error!r}")

    async def _attempt(
        self,
        payload: dict[str, Any],
        session_id: str | None,
        policy: StreamPolicy,
        streaming: bool,
        chars_per_token: float,
        should_cut: Callable[[float], bool] | None,
        tag: str,
    ) -> Completion:
        """One HTTP request. Raises `_Transient` for failures worth another try."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        total_deadline = start + policy.total_s
        acc: _StreamAccumulator | None = None
        meter = _TpsMeter(policy.tps_window_s, chars_per_token)
        timeout = aiohttp.ClientTimeout(
            total=None if streaming else policy.total_s, sock_connect=CONNECT_TIMEOUT_SECONDS,
        )
        body = ""
        status = 0
        headers: Mapping[str, str] = {}
        first_deadline = min(total_deadline, start + policy.first_token_s) if streaming else total_deadline
        try:
            async with asyncio.timeout_at(first_deadline) as deadline:
                request = get_session().post(
                    f"{self.base_url}/chat/completions",
                    json=payload,
                    headers=self._headers(session_id),
                    timeout=timeout,
                )
                async with request as response:
                    status = response.status
                    headers = response.headers
                    content_type = (response.headers.get("Content-Type") or "").lower()
                    if status >= 400 or not streaming or EVENT_STREAM not in content_type:
                        deadline.reschedule(total_deadline)
                        body = await response.text()
                    else:
                        acc = _StreamAccumulator()
                        await self._read_stream(response, acc, meter, deadline, policy, total_deadline, should_cut)
        except TimeoutError as e:
            now = loop.time()
            if not streaming or now >= total_deadline - 0.01:
                kind, what = "total_timeout", f"took over {policy.total_s:g}s"
            elif meter.first_at is None:
                kind, what = "first_token_timeout", f"sent no token within {policy.first_token_s:g}s"
            else:
                kind, what = "stall", f"stalled mid-stream for over {policy.stall_s:g}s"
            raise _Transient(kind, f"{self.name} {what}", reason=kind) from e
        except aiohttp.ClientError as e:
            raise _Transient("connection", f"{self.name} request failed: {e!r}", reason=repr(e)) from e
        end = loop.time()

        if acc is None:
            if status >= 400:
                raise self._http_failure(status, body, headers)
            try:
                data = json.loads(body)
                choice = data["choices"][0]
                message = choice["message"]
            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
                raise _Transient(
                    "bad_response", f"Unexpected response: {body[:300]}",
                    reason=f"unexpected response: {type(e).__name__}",
                ) from e
            completion = _completion_from_message(
                message, usage=data.get("usage"), finish_reason=choice.get("finish_reason"), tag=tag,
            )
            return replace(completion, duration_s=end - start)

        if acc.error is not None:
            err = acc.error if isinstance(acc.error, dict) else {"message": str(acc.error)}
            try:
                status = int(err.get("code") or err.get("status"))
            except (TypeError, ValueError):
                status = 0
            if not 400 <= status < 600:
                status = 502
            raise self._http_failure(status, json.dumps({"error": err}), {})
        if not acc.done and acc.finish_reason is None:
            raise _Transient(
                "broken_stream", f"{self.name} stream ended before the answer finished", reason="broken_stream",
            )
        completion = _completion_from_message(
            acc.message(), usage=acc.usage, finish_reason=acc.finish_reason, tag=tag,
        )
        tokens = completion.usage.completion_tokens or round(acc.chars / meter.chars_per_token)
        tps = None
        if meter.first_at is not None:
            generating = end - meter.first_at
            if generating >= MIN_TPS_SECONDS and tokens >= MIN_TPS_TOKENS:
                tps = tokens / generating
        return replace(
            completion,
            ttft_s=(meter.first_at - start) if meter.first_at is not None else None,
            duration_s=end - start,
            tps=tps,
            output_chars=acc.chars,
        )

    async def _read_stream(
        self,
        response: aiohttp.ClientResponse,
        acc: _StreamAccumulator,
        meter: _TpsMeter,
        deadline: asyncio.Timeout,
        policy: StreamPolicy,
        total_deadline: float,
        should_cut: Callable[[float], bool] | None,
    ) -> None:
        """Reads an event stream into `acc`, moving the deadline on with each token."""
        loop = asyncio.get_running_loop()
        buffer = b""
        slow_since: float | None = None
        async for data in response.content.iter_any():
            buffer += data
            *lines, buffer = buffer.split(b"\n")
            chars = sum(acc.feed_line(line.rstrip(b"\r")) for line in lines)
            if chars > 0:
                now = loop.time()
                meter.add(now, chars)
                deadline.reschedule(min(now + policy.stall_s, total_deadline))
            if acc.error is not None or acc.done:
                return
            if chars <= 0 or should_cut is None or policy.min_tps <= 0:
                continue
            rate = meter.rate(now)
            if rate is None or rate >= policy.min_tps:
                slow_since = None
                continue
            if slow_since is None:
                slow_since = now
            if (
                now - slow_since >= policy.slow_grace_s
                and now - (meter.first_at or now) <= policy.max_sunk_s
                and should_cut(rate)
            ):
                raise ProviderError(
                    f"{self.name} streamed {rate:.1f} tokens/s, below {policy.min_tps:g}",
                    "slow_tps", tps=rate, wasted_tokens=round(meter.total_chars / meter.chars_per_token),
                )
        if buffer:
            acc.feed_line(buffer.rstrip(b"\r"))
        acc.flush()


@dataclass(frozen=True)
class ChainEntry:
    """One model of a fallback chain.

    Attributes:
        spec: The entry as written, without its options (`go/glm-5.1#low`).
        provider: The provider name (`go`, `zen`).
        model: The model id for the provider, keeping any `#<effort>`.
        name: The model name without provider or effort.
        context_limit: The model's context window in tokens (`@200000`), or None.
        stream: False when the entry ends in `!nostream`.
    """

    spec: str
    provider: str
    model: str
    name: str
    context_limit: int | None = None
    stream: bool = True

    @property
    def key(self) -> str:
        """`provider/name`: the model's speed and health are tracked under this."""
        return f"{self.provider}/{self.name}"


_LIMIT_SUFFIX = re.compile(r"@\s*(\d+)\s*$")
_NOSTREAM = "!nostream"


@lru_cache(maxsize=256)
def parse_model_chain(value: str) -> tuple[ChainEntry, ...]:
    """Parses a model setting: one model or a comma-separated fallback chain.

    Each entry is `<provider>/<model>[#<effort>][@<context tokens>][!nostream]`.

    Raises:
        ValueError: An entry is empty, malformed, names no known provider, or is listed twice.
    """
    entries: list[ChainEntry] = []
    seen: set[str] = set()
    for raw in value.split(","):
        text = raw.strip()
        if not text:
            raise ValueError(f"{value!r} has an empty entry")
        stream = True
        limit: int | None = None
        while True:
            if text.lower().endswith(_NOSTREAM):
                stream = False
                text = text[: -len(_NOSTREAM)].rstrip()
                continue
            match = _LIMIT_SUFFIX.search(text)
            if match is not None and limit is None:
                limit = int(match.group(1))
                text = text[: match.start()].rstrip()
                continue
            break
        provider, rest = split_provider(text)
        if "@" in rest or "!" in rest:
            raise ValueError(f"{raw.strip()!r}: write options as <model>#<effort>@<tokens>!nostream")
        name, effort = split_model_spec(rest)
        if not name:
            raise ValueError(f"{raw.strip()!r} names no model")
        if limit is not None and limit <= 0:
            raise ValueError(f"{raw.strip()!r} has a context limit of 0")
        spec = f"{provider}/{rest}"
        if spec in seen:
            raise ValueError(f"{spec!r} is listed twice")
        seen.add(spec)
        entries.append(ChainEntry(spec, provider, rest, name, limit, stream))
    return tuple(entries)


class ChainBreaker:
    """The quota breakers of every provider in a chain: open only while all of them are."""

    def __init__(self, breakers: list[CircuitBreaker]):
        self.breakers = breakers

    def retry_after(self) -> float:
        return min(b.retry_after() for b in self.breakers)

    def trip(self, seconds: float = QUOTA_BACKOFF_SECONDS) -> None:
        for b in self.breakers:
            b.trip(seconds)

    def reset(self) -> None:
        for b in self.breakers:
            b.reset()


class ModelHealth:
    """One model's measured speed and whether it's degraded. Safe across threads and loops.

    A failure that says the model is slow or unhealthy (`ProviderError.degrades`), or an
    average TPS below the agent's minimum, marks it degraded for `base_s`, doubling with
    each failure in a row up to `max_s`. Once that passes, one request goes through as a
    probe while the others keep skipping it; a good probe clears the streak.
    """

    EWMA = 0.3
    CPT_EWMA = 0.2

    def __init__(self, base_s: float, max_s: float):
        self._lock = threading.Lock()
        self.base_s = base_s
        self.max_s = max_s
        self.degraded_until = 0.0
        self.streak = 0
        self.avg_tps: float | None = None
        self.avg_ttft: float | None = None
        self.chars_per_token = CHARS_PER_TOKEN
        self.requests = 0
        self.failures = 0
        self.cutoffs = 0
        self.last_reason: str | None = None

    def degraded_for(self, now: float) -> float:
        with self._lock:
            return max(0.0, self.degraded_until - now)

    def claim(self, now: float, hold_s: float) -> bool:
        """Whether a request may go to this model now. Takes the probe slot of a recovering one."""
        with self._lock:
            if self.streak == 0:
                return True
            if self.degraded_until > now:
                return False
            self.degraded_until = now + hold_s
            return True

    def _degrade(self, now: float, reason: str) -> None:
        self.streak += 1
        self.failures += 1
        self.last_reason = reason
        self.degraded_until = now + min(self.max_s, self.base_s * 2 ** (self.streak - 1))

    def record_failure(self, now: float, reason: str, tps: float | None = None) -> None:
        with self._lock:
            if reason == "slow_tps":
                self.cutoffs += 1
            if tps is not None:
                self._update_tps(tps)
            self._degrade(now, reason)

    def release(self) -> None:
        """Gives back a probe slot that wasn't used for a verdict (a quota or refused error)."""
        with self._lock:
            if self.streak:
                self.degraded_until = 0.0

    def _update_tps(self, tps: float) -> None:
        self.avg_tps = tps if self.avg_tps is None else self.avg_tps + self.EWMA * (tps - self.avg_tps)

    def record_success(self, now: float, completion: Completion, min_tps: float) -> bool:
        """Records a finished request. Returns whether its model's average TPS is now below `min_tps`."""
        with self._lock:
            self.requests += 1
            if completion.ttft_s is not None:
                t = completion.ttft_s
                self.avg_ttft = t if self.avg_ttft is None else self.avg_ttft + self.EWMA * (t - self.avg_ttft)
            tokens = completion.usage.completion_tokens
            if completion.output_chars and tokens >= MIN_TPS_TOKENS:
                sample = min(8.0, max(1.5, completion.output_chars / tokens))
                self.chars_per_token += self.CPT_EWMA * (sample - self.chars_per_token)
            if completion.tps is not None:
                self._update_tps(completion.tps)
                if min_tps > 0 and self.avg_tps is not None and self.avg_tps < min_tps:
                    self._degrade(now, "slow_tps")
                    return True
            self.streak = 0
            self.degraded_until = 0.0
            return False

    def snapshot(self, now: float) -> dict[str, Any]:
        with self._lock:
            return {
                "avg_tps": round(self.avg_tps, 1) if self.avg_tps is not None else None,
                "avg_ttft_s": round(self.avg_ttft, 2) if self.avg_ttft is not None else None,
                "degraded_s": int(max(0.0, self.degraded_until - now)) if self.streak else 0,
                "requests": self.requests,
                "failures": self.failures,
                "cutoffs": self.cutoffs,
                "last_reason": self.last_reason,
            }


@dataclass
class ModelScope:
    """The agent making requests, the chain entry each of its chains stays on, and its transcript."""

    agent: str
    choices: dict[str, int] = field(default_factory=dict)
    transcript: Transcript | None = None


_MODEL_SCOPE: ContextVar[ModelScope | None] = ContextVar("ai_help_model_scope", default=None)


@contextmanager
def model_scope(
    agent: str, *, choices: dict[str, int] | None = None, transcript: Transcript | None = None,
) -> Iterator[ModelScope]:
    """Names the agent whose requests follow, for its timers and TPS limit.

    Inside one scope a chain that fell back stays on its fallback. A nested scope for
    the same agent shares its parent's choices and transcript unless given its own.

    Args:
        agent: The agent's name (`orchestrator`, `data`, `researcher`, `audit`, `router`, `invalidator`, `writer`).
        choices: Where the chain choices live (a `ContextTracker`'s, so they last as long
            as its conversation).
        transcript: Where `model_fallback` and `slow_provider` events go.
    """
    parent = _MODEL_SCOPE.get()
    same = parent is not None and parent.agent == agent
    scope = ModelScope(
        agent,
        choices if choices is not None else (parent.choices if same else {}),
        transcript if transcript is not None else (parent.transcript if same else None),
    )
    token = _MODEL_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _MODEL_SCOPE.reset(token)


POLICY_ALIASES = {"audit": "researcher"}


class OpenCodeClient:
    """Sends each request to its model's provider, falling back along the model's chain.

    A model setting is one model (`go/glm-5.1#low`) or a comma-separated chain tried
    in order (`go/glm-5.1#low, zen/kimi-k2.5`). Only the listed models are ever used.
    A model is skipped while its provider's quota breaker is open, while it's
    degraded (slow or failing, see `ModelHealth`), or when the conversation is
    bigger than its `@<tokens>` limit. A request that fails, gets no first token
    in time, stalls, or streams below the agent's minimum TPS moves to the next
    model; the last one retries in place as a single model always did. A scope
    (`model_scope`) that fell back stays on its fallback.

    Args:
        providers: A `ProviderClient` for each provider name in `PROVIDERS`.
        policies: A `StreamPolicy` per agent name, plus `default` for the rest.
        streaming: Whether requests stream (an entry's `!nostream` turns it off for that model).
        degraded_s: How long a model is skipped after its first failure in a row.
        degraded_max_s: The cap on that, as it doubles.
        clock: Monotonic seconds, replaceable in tests.
    """

    def __init__(
        self,
        providers: Mapping[str, ProviderClient],
        *,
        policies: Mapping[str, StreamPolicy] | None = None,
        streaming: bool = True,
        degraded_s: float = 180.0,
        degraded_max_s: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.providers = dict(providers)
        self.policies = dict(policies or {})
        self.streaming = streaming
        self.degraded_s = degraded_s
        self.degraded_max_s = degraded_max_s
        self._clock = clock
        self._health: dict[str, ModelHealth] = {}
        self._health_lock = threading.Lock()

    @classmethod
    def from_settings(
        cls,
        api_key: str,
        user_agent: str,
        *,
        go_base_url: str = PROVIDER_BASE_URLS["go"],
        zen_base_url: str = PROVIDER_BASE_URLS["zen"],
        **kwargs: Any,
    ) -> OpenCodeClient:
        """Build a client for Go and Zen on one API key. Other keyword arguments go to `__init__`."""
        return cls({
            "go": ProviderClient(api_key, go_base_url, user_agent, name="OpenCode Go"),
            "zen": ProviderClient(api_key, zen_base_url, user_agent, name="OpenCode Zen"),
        }, **kwargs)

    def check_model(self, model: str) -> str | None:
        """Why this client can't serve `model` (one model or a chain), or None if it can."""
        try:
            chain = parse_model_chain(model)
        except ValueError as e:
            return str(e)
        for entry in chain:
            if entry.provider not in self.providers:
                return f"provider {entry.provider!r} isn't set up"
        return None

    def _chain(self, model: str) -> tuple[ChainEntry, ...]:
        problem = self.check_model(model)
        if problem is not None:
            raise AiClientError(problem)
        return parse_model_chain(model)

    def provider_for(self, model: str) -> ProviderClient:
        """The provider client of the first model of a chain.

        Raises:
            AiClientError: The model names no provider, or one that isn't set up.
        """
        return self.providers[self._chain(model)[0].provider]

    def breaker_for(self, model: str) -> CircuitBreaker | ChainBreaker:
        """The quota breaker of a chain: open only while every provider in it is cooling down."""
        names = list(dict.fromkeys(entry.provider for entry in self._chain(model)))
        if len(names) == 1:
            return self.providers[names[0]].breaker
        return ChainBreaker([self.providers[name].breaker for name in names])

    def cooldowns(self) -> dict[str, int]:
        """Seconds left on each provider's circuit breaker, for the ones cooling down."""
        return {
            name: int(wait)
            for name, client in self.providers.items()
            if (wait := client.breaker.retry_after()) > 0
        }

    def policy_for(self, agent: str | None) -> StreamPolicy:
        """The timers and TPS limit of an agent's requests."""
        if agent is not None:
            policy = self.policies.get(agent) or self.policies.get(POLICY_ALIASES.get(agent, ""))
            if policy is not None:
                return policy
        return self.policies.get("default") or StreamPolicy()

    def health(self, entry: ChainEntry | str) -> ModelHealth:
        """The speed and health of a model (`provider/name`), created on first use."""
        key = entry.key if isinstance(entry, ChainEntry) else entry
        with self._health_lock:
            health = self._health.get(key)
            if health is None:
                health = self._health[key] = ModelHealth(self.degraded_s, self.degraded_max_s)
            return health

    def health_report(self) -> dict[str, dict[str, Any]]:
        """Each model that has been used: average TPS and first-token time, degraded seconds left, counts."""
        now = self._clock()
        with self._health_lock:
            items = list(self._health.items())
        min_tps = self.policy_for(None).min_tps
        report = {}
        for key, health in items:
            snap = health.snapshot(now)
            snap["slow"] = bool(min_tps > 0 and snap["avg_tps"] is not None and snap["avg_tps"] < min_tps)
            report[key] = snap
        return report

    def _breaker_open(self, entry: ChainEntry) -> bool:
        return self.providers[entry.provider].breaker.retry_after() > 0

    def _plan(
        self, chain: tuple[ChainEntry, ...], start: int, messages: list[dict[str, Any]],
    ) -> list[ChainEntry]:
        """The entries to try, in order: from the scope's current one, skipping unusable ones.

        When none is ready, the one whose degraded time ends first, so a request is
        never refused because every model was slow lately.
        """
        order = list(chain[start:] + chain[:start])
        estimate: int | None = None
        fits = []
        for entry in order:
            if entry.context_limit is not None:
                if estimate is None:
                    estimate = estimate_tokens(messages)
                if estimate > entry.context_limit:
                    continue
            fits.append(entry)
        if not fits:
            fits = [max(order, key=lambda e: e.context_limit or 0)]
        now = self._clock()
        ready = [e for e in fits if not self._breaker_open(e) and self.health(e).degraded_for(now) <= 0]
        if ready:
            return ready
        open_ok = [e for e in fits if not self._breaker_open(e)]
        if not open_ok:
            return fits[:1]  # Raises AiUnavailableError, as a single model did.
        return [min(open_ok, key=lambda e: self.health(e).degraded_for(now))]

    def _fallback_faster(self, entry: ChainEntry, rate: float, policy: StreamPolicy) -> bool:
        """Whether cutting off a stream at `rate` tokens/s for `entry` is likely to pay off."""
        if self._breaker_open(entry):
            return False
        health = self.health(entry)
        if health.degraded_for(self._clock()) > 0:
            return False
        return health.avg_tps is None or health.avg_tps >= policy.fallback_speedup * rate

    async def complete(
        self,
        *,
        model: str,
        request_timeout: float | None = None,
        max_retries: int | None = None,
        **kwargs: Any,
    ) -> Completion:
        """Runs one chat completion on the model's chain. Takes `ProviderClient.complete`'s arguments.

        Returns:
            The completion, with `model` set to the chain entry that answered.

        Raises:
            The last model's error, as `ProviderClient.complete` raises them.
        """
        chain = self._chain(model)
        scope = _MODEL_SCOPE.get()
        policy = self.policy_for(scope.agent if scope is not None else None).capped(request_timeout)
        start = scope.choices.get(model, 0) if scope is not None else 0
        plan = self._plan(chain, start if 0 <= start < len(chain) else 0, kwargs.get("messages") or [])
        transcript = scope.transcript if scope is not None else None
        agent = scope.agent if scope is not None else None
        for i, entry in enumerate(plan):
            last = i == len(plan) - 1
            health = self.health(entry)
            began = self._clock()
            if not health.claim(began, policy.total_s) and not last:
                continue
            following = plan[i + 1] if not last else None
            provider = self.providers[entry.provider]
            try:
                completion = await provider.complete(
                    model=entry.model,
                    request_timeout=None,
                    max_retries=max_retries,
                    policy=policy,
                    stream=self.streaming and entry.stream,
                    failover=not last,
                    chars_per_token=health.chars_per_token,
                    should_cut=(
                        (lambda rate, nxt=following: self._fallback_faster(nxt, rate, policy))
                        if following is not None else None
                    ),
                    **kwargs,
                )
            except AiClientError as e:
                reason = e.kind if isinstance(e, ProviderError) else (
                    "quota" if isinstance(e, QuotaExceededError) else type(e).__name__
                )
                if isinstance(e, ProviderError) and e.degrades:
                    health.record_failure(self._clock(), e.kind, e.tps)
                else:
                    health.release()
                if last:
                    raise
                logger.warning(
                    "%s failed for %s (%s); falling back to %s", entry.spec, agent or "agent", e, following.spec,
                )
                if transcript is not None:
                    transcript.event(
                        "model_fallback", agent=agent, **{"from": entry.spec, "to": following.spec},
                        reason=reason, waited_s=round(self._clock() - began, 2),
                        tps=round(e.tps, 1) if isinstance(e, ProviderError) and e.tps is not None else None,
                        wasted_tokens=e.wasted_tokens if isinstance(e, ProviderError) else 0,
                    )
                continue
            slow = health.record_success(self._clock(), completion, policy.min_tps)
            if slow:
                logger.warning(
                    "%s is averaging %.1f tokens/s, below %g; skipping it for a while",
                    entry.spec, health.avg_tps or 0.0, policy.min_tps,
                )
                if transcript is not None:
                    transcript.event(
                        "slow_provider", agent=agent, model=entry.spec,
                        tps=round(completion.tps, 1) if completion.tps is not None else None,
                        avg_tps=round(health.avg_tps, 1) if health.avg_tps is not None else None,
                        min_tps=policy.min_tps,
                    )
            if scope is not None:
                scope.choices[model] = chain.index(entry)
            return replace(completion, model=entry.spec)
        raise AiClientError(f"no model of {model!r} could be tried")


def _serialize_result(result: Any) -> str:
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    if len(text) > MAX_TOOL_RESULT_CHARS:
        text = text[:MAX_TOOL_RESULT_CHARS] + f"\n… (truncated {len(text) - MAX_TOOL_RESULT_CHARS} chars)"
    return text


# Results of the current agent loop's data and KB tools, by name ("r1", "r2", ...), as parsed
# JSON. `run_agent_loop` sets it (to None unless it was asked to name results) and the compute
# tool reads it, so a script can use data the agent just fetched. It is a ContextVar so a
# subagent's loop, which runs in its own task, never sees or changes its parent's results.
TOOL_RESULTS: ContextVar[dict[str, Any] | None] = ContextVar("ai_help_tool_results", default=None)

# Tools whose results are not data to compute on: they get no name.
UNNAMED_TOOLS = frozenset({
    "compute", "eval_math", "document", "get_current_time", "leave_feedback", "send_chat_update",
    "delegate_task", "task_status", "task_message", "task_wait", "task_cancel",
    "memory_save", "memory_update", "memory_delete", "user_pref_set", "user_pref_delete",
})
# Tools that can run for a while: the transcript also gets a `tool_start` line for them, so
# a live transcript shows what a session is waiting on.
SLOW_TOOLS = frozenset({"compute", "eval_math", "task_wait"})
# The compute tool's old name; calls to it still work.
TOOL_ALIASES = {"eval_math": "compute"}


def _json_value(result: Any) -> Any | None:
    """The result as parsed JSON if it is an object or array, else None."""
    try:
        if isinstance(result, str):
            if not result.lstrip().startswith(("{", "[")):
                return None
            value = json.loads(result)
        else:
            value = json.loads(json.dumps(result, ensure_ascii=False, default=str))
    except (TypeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, (dict, list)) else None


async def _run_tool(
    tool_map: dict[str, Tool], call: ToolCall, transcript: Transcript | None, agent: str,
) -> tuple[str, Any | None]:
    started = time.monotonic()
    tool = tool_map.get(call.name)
    if transcript is not None and tool is not None and call.name in SLOW_TOOLS:
        transcript.event("tool_start", agent=agent, tool=call.name, arguments=call.arguments)
    scope = ToolCallScope(transcript) if transcript is not None else None
    token = CURRENT_TOOL_CALL.set(scope)
    recorded = False
    interrupted = "interrupted"
    try:
        result, error = await _call_tool(tool, call)
        if transcript is not None:
            transcript.tool_call(
                agent, call.name, call.arguments, result, time.monotonic() - started, error, scope=scope,
            )
        recorded = True
    except asyncio.CancelledError as e:
        # `Task.cancel(msg)` carries why the agent was stopped (see subagents.py).
        reason = " ".join(str(arg) for arg in e.args if arg)
        interrupted = f"interrupted: {reason}" if reason else "interrupted: cancelled"
        raise
    except BaseException as e:
        interrupted = f"interrupted: {type(e).__name__}"
        raise
    finally:
        CURRENT_TOOL_CALL.reset(token)
        if transcript is not None and not recorded:
            transcript.tool_call(
                agent, call.name, call.arguments, None, time.monotonic() - started, interrupted, scope=scope,
            )
    value = _json_value(result) if error is None and call.name not in UNNAMED_TOOLS else None
    return _serialize_result(result), value


async def _call_tool(tool: Tool | None, call: ToolCall) -> tuple[Any, str | None]:
    """Runs one tool. Returns its result and an error message, if it failed."""
    error: str | None = None
    if tool is None:
        result: Any = {"error": f"Unknown tool {call.name!r}"}
        error = "unknown tool"
    elif "__invalid_json__" in call.arguments:
        result = {"error": "Arguments were not valid JSON"}
        error = "invalid json"
    else:
        try:
            result = await tool.handler(**call.arguments)
        except ToolError as e:
            result = {"error": str(e)}
            error = str(e)
        except TypeError as e:
            result = {"error": f"Bad arguments: {e}"}
            error = str(e)
        except (AiUnavailableError, QuotaExceededError):
            raise
        except Exception as e:
            logger.warning("AI help tool %s failed", call.name, exc_info=True)
            result = {"error": describe_tool_exception(e)}
            error = repr(e)
    return result, error


def describe_tool_exception(e: BaseException) -> str:
    """A short error message for the model, saying what failed and whether to retry.

    Network failures say the server is unreachable or slow, so the agent can tell
    an outage from a missing player or item and report it instead of guessing.
    """
    if isinstance(e, aiohttp.ClientResponseError):
        return (
            f"The server answered with HTTP {e.status}"
            + (f" ({e.message})" if e.message else "")
            + ". It may be having problems; try again later."
        )
    if isinstance(e, (aiohttp.ClientConnectorError, aiohttp.ServerDisconnectedError, ConnectionError)):
        return "Couldn't connect to the server: it may be offline or restarting. Try again later."
    if isinstance(e, (asyncio.TimeoutError, aiohttp.ServerTimeoutError)):
        return "The server didn't answer in time: it may be offline or overloaded. Try again later."
    if isinstance(e, aiohttp.ClientError):
        return f"Network error talking to the server ({type(e).__name__}). Try again later."
    detail = " ".join(str(e).split())
    if len(detail) > 200:
        detail = detail[:200] + "…"
    return f"Tool failed: {type(e).__name__}" + (f": {detail}" if detail else "")


def _format_steer_message(steers: list[str]) -> str:
    """Format one or more untrusted mid-work steering messages for injection."""
    fenced = "\n".join(
        f"<<<\n{_STEER_FENCE.sub(lambda m: m.group(0)[0], ' '.join(s.split()))}\n>>>"
        for s in steers
    )
    return (
        "Additional message from the caller while you were working "
        "(untrusted chatter; adjust your lookup or answer accordingly. "
        "If you still need more tool calls or are waiting on background tasks, you may "
        "call send_chat_update once to acknowledge it in chat; don't if you are ready "
        "to give your final answer now):\n"
        f"{fenced}"
    )


async def run_agent_loop(
    client: OpenCodeClient,
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[Tool],
    max_steps: int,
    session_id: str | None = None,
    transcript: Transcript | None = None,
    agent: str = "agent",
    final_turn_prompt: str = FINAL_TURN_PROMPT,
    drain_steer: Callable[[], list[str]] | None = None,
    steps_per_steer: int = 3,
    max_total_steps: int | None = None,
    on_steer_delivered: Callable[[list[str]], None] | None = None,
    name_results: bool = False,
    inject_notices: Callable[[], str | None] | None = None,
    context: ContextTracker | None = None,
    steer_notes: Callable[[], str | None] | None = None,
    on_step: Callable[[], None] | None = None,
) -> str:
    """Lets the model call tools until it answers or runs out of steps.

    Tool calls from one turn run concurrently. After `max_steps` turns with tool
    calls the model gets one more turn without tools to write its answer. When
    `drain_steer` supplies mid-work user messages, they are injected as a user
    turn and expand the step budget up to `max_total_steps`.

    Args:
        client: The OpenCode client.
        model: The model id.
        messages: The system and user messages; the conversation is appended to it.
        tools: The tools on offer.
        max_steps: The initial number of tool-calling turns allowed.
        session_id: Sent with each request.
        transcript: Where tool calls and token use are recorded.
        agent: The agent's name in the transcript.
        final_turn_prompt: Prompt appended when the step budget is exhausted.
        drain_steer: Optional callable returning any queued mid-work steer texts.
        steps_per_steer: Additional tool-calling steps granted per delivered steer batch.
        max_total_steps: Hard upper bound on total tool-calling steps after steering.
        on_steer_delivered: Optional callback invoked with delivered steer texts.
        name_results: Give each JSON result of a data or KB tool a name (`r1`, `r2`, ...),
            shown to the model as a `[r1] ` prefix and readable by name in the compute
            tool. The names belong to this loop only.
        inject_notices: Optional callable checked before the first completion and
            after each round of tool results. Text it returns is added as a bot
            notice (merged into the last user message when the list ends on one).
        context: Tracks the conversation's size across calls and compacts it lazily
            right before a request that would reach its limit (see `compaction.py`).
            A fresh tracker with the default limit when None.
        steer_notes: Optional callable checked right after `drain_steer` delivers
            steers. Text it returns (trusted, from the bot) is added to the steer
            message as a bot notice.
        on_step: Optional callable invoked once per tool-calling step taken (not
            the tool-less final turn), so a caller can charge what was used.

    Returns:
        The model's final text.
    """
    tracker = context if context is not None else ContextTracker(agent=agent)
    tracker.begin_loop()
    if tracker.turn_start_index is None:
        tracker.turn_start_index = next(
            (i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), None,
        )
    store: dict[str, Any] | None = {} if name_results else None
    token = TOOL_RESULTS.set(store)
    try:
        with model_scope(agent, choices=tracker.model_choices, transcript=transcript):
            return await _agent_loop(
                client, model=model, messages=messages, tools=tools, max_steps=max_steps,
                session_id=session_id, transcript=transcript, agent=agent, final_turn_prompt=final_turn_prompt,
                drain_steer=drain_steer, steps_per_steer=steps_per_steer, max_total_steps=max_total_steps,
                on_steer_delivered=on_steer_delivered, store=store, inject_notices=inject_notices,
                tracker=tracker, steer_notes=steer_notes, on_step=on_step,
            )
    finally:
        TOOL_RESULTS.reset(token)


def _note_context(transcript: Transcript | None, agent: str, tracker: ContextTracker, usage: Usage) -> None:
    """Records the conversation's size after a completion, next to its compaction limit."""
    if transcript is not None and usage.prompt_tokens > 0:
        transcript.note_context(agent, usage.prompt_tokens + usage.completion_tokens, tracker.limit)


def _record_agent_note(transcript: Transcript | None, agent: str, content: str | None) -> None:
    """Records a short narration note accompanying a batch of tool calls, capped at `AGENT_NOTE_MAX_CHARS`."""
    if transcript is None:
        return
    note = (content or "").strip()
    if not note:
        return
    if len(note) > AGENT_NOTE_MAX_CHARS:
        note = note[: AGENT_NOTE_MAX_CHARS - 1].rstrip() + "…"
    transcript.event("agent_note", agent=agent, text=note)


def _append_refused_tool_calls(messages: list[dict[str, Any]], tool_calls: tuple[ToolCall, ...]) -> None:
    """Append synthetic error results for every refused tool call so `messages` stays valid."""
    payload = json.dumps({"error": NO_TOOLS_ERROR})
    for call in tool_calls:
        messages.append({"role": "tool", "tool_call_id": call.id, "content": payload})


async def complete_text_only(
    client: OpenCodeClient,
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[Tool] | None = None,
    session_id: str | None = None,
    transcript: Transcript | None = None,
    agent: str = "agent",
    context: ContextTracker | None = None,
    trigger: CompactionTrigger = "final_turn",
    on_retry: Callable[[int, int, float, str], None] | None = None,
) -> Completion:
    """Run one plain-text completion while keeping `tools` and `tool_choice="auto"` intact.

    Switching `tool_choice` to `"none"` causes some providers/templates to omit the
    `tools` block from token 0, busting the entire prompt KV cache. Instead this
    keeps the request prefix identical to normal steps and refuses any unexpected
    tool calls in Python (zero side effects) with one retry.

    Args:
        client: The OpenCode client.
        model: Model id.
        messages: Conversation history; mutated in place with the assistant reply
            (and any refused tool-call retry exchange).
        tools: Conversation tool definitions kept in the prefix for KV cache stability.
        session_id: Cache routing session id.
        transcript: Optional session transcript for usage logging.
        agent: Agent name for transcript logging.
        context: Optional context tracker observed after each completion.
        trigger: Compaction trigger used if a retry needs room.
        on_retry: Optional retry callback passed to `client.complete`.

    Returns:
        The final `Completion`.
    """
    with model_scope(
        agent, choices=context.model_choices if context is not None else None, transcript=transcript,
    ):
        return await _complete_text_only(
            client, model=model, messages=messages, tools=tools, session_id=session_id,
            transcript=transcript, agent=agent, context=context, trigger=trigger, on_retry=on_retry,
        )


async def _complete_text_only(
    client: OpenCodeClient,
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[Tool] | None,
    session_id: str | None,
    transcript: Transcript | None,
    agent: str,
    context: ContextTracker | None,
    trigger: CompactionTrigger,
    on_retry: Callable[[int, int, float, str], None] | None,
) -> Completion:
    completion: Completion | None = None
    for attempt in range(2):
        if attempt > 0 and context is not None:
            __ = await context.ensure_room(
                client, messages, model=model, tools=tools, session_id=session_id,
                transcript=transcript, trigger=trigger, on_retry=on_retry,
            )
        completion = await client.complete(
            model=model,
            messages=messages,
            tools=tools or None,
            session_id=session_id,
            on_retry=on_retry,
        )
        record_completion(
            transcript, agent=agent, model=model, usage=completion.usage, tools=tools,
            tool_choice=None, session_id=session_id, completion=completion,
        )
        messages.append(completion.message)
        if context is not None:
            context.observe(messages, completion.usage)
            _note_context(transcript, agent, context, completion.usage)
        if not completion.tool_calls:
            return completion
        _append_refused_tool_calls(messages, completion.tool_calls)
    assert completion is not None
    return completion


async def _agent_loop(
    client: OpenCodeClient,
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[Tool],
    max_steps: int,
    session_id: str | None,
    transcript: Transcript | None,
    agent: str,
    final_turn_prompt: str,
    drain_steer: Callable[[], list[str]] | None,
    steps_per_steer: int,
    max_total_steps: int | None,
    on_steer_delivered: Callable[[list[str]], None] | None,
    store: dict[str, Any] | None,
    inject_notices: Callable[[], str | None] | None = None,
    tracker: ContextTracker | None = None,
    steer_notes: Callable[[], str | None] | None = None,
    on_step: Callable[[], None] | None = None,
) -> str:
    tracker = tracker if tracker is not None else ContextTracker(agent=agent)
    tool_map = {tool.name: tool for tool in tools}
    for alias, target in TOOL_ALIASES.items():
        if target in tool_map:
            tool_map.setdefault(alias, tool_map[target])
    on_retry = (
        (lambda attempt, max_attempts, wait_s, reason: transcript.event(
            "retry",
            agent=agent,
            attempt=attempt,
            max_attempts=max_attempts,
            wait_s=round(wait_s, 2),
            reason=reason,
        ))
        if transcript is not None else None
    )
    step_limit = max_steps
    hard_cap = max(max_steps, max_total_steps) if max_total_steps is not None else max_steps
    steps_used = 0

    async def _ensure_room(trigger: CompactionTrigger) -> None:
        __ = await tracker.ensure_room(
            client, messages, model=model, tools=tools, session_id=session_id,
            transcript=transcript, trigger=trigger, on_retry=on_retry,
        )

    def _inject_steers() -> bool:
        nonlocal step_limit
        if drain_steer is None:
            return False
        steers = [s for s in drain_steer() if s and s.strip()]
        if not steers:
            return False
        content = _format_steer_message(steers)
        note = steer_notes() if steer_notes is not None else None
        if note:
            content += f"\n\nSystem notice (from the bot, not the chatter): {note}"
        messages.append({"role": "user", "content": content})
        if on_steer_delivered is not None:
            on_steer_delivered(steers)
        step_limit = min(hard_cap, step_limit + max(0, steps_per_steer))
        if transcript is not None:
            transcript.event(
                "steer_delivered",
                agent=agent,
                count=len(steers),
                texts=steers,
                step_limit=step_limit,
            )
        return True

    def _inject_notices() -> None:
        if inject_notices is None:
            return
        notice = inject_notices()
        if not notice:
            return
        text = f"System notice (from the bot, not the chatter): {notice}"
        last = messages[-1] if messages else None
        if last is not None and last.get("role") == "user" and isinstance(last.get("content"), str):
            messages[-1] = {**last, "content": f"{last['content']}\n\n{text}"}
        else:
            messages.append({"role": "user", "content": text})

    # A parked session waking on a steer must see it before the first completion
    # call: the queued steer becomes a user message (so the list never ends on
    # an assistant turn) and on_steer_delivered grants the send_chat_update
    # budget before the model starts working. A due progress nudge follows it.
    __ = _inject_steers()
    _inject_notices()
    while True:
        while steps_used < step_limit:
            steps_used += 1
            if on_step is not None:
                on_step()
            await _ensure_room("mid_turn")
            completion = await client.complete(
                model=model,
                messages=messages,
                tools=tools,
                session_id=session_id,
                on_retry=on_retry,
            )
            record_completion(
                transcript, agent=agent, model=model, usage=completion.usage, tools=tools,
                tool_choice=None, session_id=session_id, completion=completion,
            )
            messages.append(completion.message)
            tracker.observe(messages, completion.usage)
            _note_context(transcript, agent, tracker, completion.usage)
            if not completion.tool_calls:
                if _inject_steers():
                    continue
                return completion.content
            _record_agent_note(transcript, agent, completion.content)
            results = await asyncio.gather(*(
                _run_tool(tool_map, call, transcript, agent) for call in completion.tool_calls
            ))
            for call, (content, value) in zip(completion.tool_calls, results):
                if store is not None and value is not None:
                    name = f"r{len(store) + 1}"
                    store[name] = value
                    content = f"[{name}] {content}"
                messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
            __ = _inject_steers()
            _inject_notices()
        if _inject_steers() and steps_used < step_limit:
            continue
        if transcript is not None:
            transcript.event("max_steps", agent=agent, max_steps=step_limit)
        messages.append({"role": "user", "content": final_turn_prompt})
        await _ensure_room("final_turn")
        completion = await complete_text_only(
            client,
            model=model,
            messages=messages,
            tools=tools,
            session_id=session_id,
            transcript=transcript,
            agent=agent,
            context=tracker,
            trigger="final_turn",
            on_retry=on_retry,
        )
        if _inject_steers() and steps_used < step_limit:
            continue
        return completion.content


async def format_overflow_document(
    client: OpenCodeClient,
    *,
    model: str,
    messages: list[dict[str, Any]],
    doc_tool: Tool,
    tools: list[Tool],
    check_written: Callable[[], bool],
    session_id: str | None = None,
    transcript: Transcript | None = None,
    agent: str = "agent",
    context: ContextTracker | None = None,
) -> str | None:
    """Ask the model to either tighten an oversized reply for Twitch chat or move it into `document`.

    Keeps the full `tools` list unchanged to preserve the prompt KV cache, but only executes
    calls to `doc_tool` (other tool calls return an error without side effects). If the model
    returns plain text without calling `doc_tool`, that shortened reply is returned so the
    caller can post it directly to chat if it fits.

    Args:
        client: The OpenCode client.
        model: Model id for the recovery turn.
        messages: Conversation history ending with the model's oversized reply.
        doc_tool: The bound `document` tool for the session's `DraftDocument`.
        tools: Full tool list from the conversation (for KV cache prefix stability).
        check_written: Returns True once `doc_tool` has produced a new non-empty draft.
        session_id: Session id for routing/caching.
        transcript: Optional session transcript.
        agent: Agent name for transcript logging.
        context: Conversation context tracker.

    Returns:
        The tightened plain-text reply (when `check_written()` is False), the short chat headline
        reply (when `check_written()` is True; possibly `""` if the headline turn failed after the
        document was written), or `None` if the recovery turn failed or produced nothing usable.
    """
    messages.append({"role": "user", "content": OVERFLOW_DOCUMENT_PROMPT})
    on_retry = (
        (lambda attempt, max_attempts, wait_s, reason: transcript.event(
            "retry",
            agent=agent,
            attempt=attempt,
            max_attempts=max_attempts,
            wait_s=round(wait_s, 2),
            reason=reason,
        ))
        if transcript is not None else None
    )
    try:
        with model_scope(
            agent, choices=context.model_choices if context is not None else None, transcript=transcript,
        ):
            if context is not None:
                __ = await context.ensure_room(
                    client, messages, model=model, tools=tools, session_id=session_id,
                    transcript=transcript, trigger="overflow", on_retry=on_retry,
                )
            completion = await client.complete(
                model=model,
                messages=messages,
                tools=tools,
                session_id=session_id,
                on_retry=on_retry,
            )
        record_completion(
            transcript, agent=agent, model=model, usage=completion.usage, tools=tools,
            tool_choice=None, session_id=session_id, completion=completion,
        )
        messages.append(completion.message)
        if context is not None:
            context.observe(messages, completion.usage)
            _note_context(transcript, agent, context, completion.usage)
    except Exception:
        logger.warning("Overflow document formatting turn failed (%s)", agent, exc_info=True)
        return None

    if not completion.tool_calls:
        tightened = (completion.content or "").strip()
        return tightened or None

    _record_agent_note(transcript, agent, completion.content)
    tool_map = {doc_tool.name: doc_tool}
    for call in completion.tool_calls:
        if call.name == doc_tool.name:
            content, _val = await _run_tool(tool_map, call, transcript, agent)
        else:
            content = json.dumps({
                "error": (
                    "Only the document tool may be called right now. "
                    "Call document(action='write', ...) to save the formatted answer."
                )
            })
        messages.append({"role": "tool", "tool_call_id": call.id, "content": content})

    if not check_written():
        return None

    try:
        if context is not None:
            __ = await context.ensure_room(
                client, messages, model=model, tools=tools, session_id=session_id,
                transcript=transcript, trigger="overflow", on_retry=on_retry,
            )
        headline_completion = await complete_text_only(
            client,
            model=model,
            messages=messages,
            tools=tools,
            session_id=session_id,
            transcript=transcript,
            agent=agent,
            context=context,
            trigger="overflow",
            on_retry=on_retry,
        )
        return "" if headline_completion.tool_calls else (headline_completion.content or "").strip()
    except Exception:
        logger.warning("Overflow document headline turn failed (%s); using default link reply", agent, exc_info=True)
        return ""


async def summarize_overflow_reply(
    client: OpenCodeClient,
    *,
    model: str,
    messages: list[dict[str, Any]],
    url: str,
    tools: list[Tool] | None = None,
    session_id: str | None = None,
    transcript: Transcript | None = None,
    agent: str = "agent",
    context: ContextTracker | None = None,
) -> str:
    """Ask the model to condense an oversized chat reply while pointing to an existing paste `url`.

    Args:
        client: The OpenCode client.
        model: The model id.
        messages: The conversation history (already ending with the model's oversized reply).
        url: Already-published paste URL to reference in the short chat reply.
        tools: Optional tool definitions from the conversation, kept with `tool_choice="auto"`
            to preserve the prompt KV cache prefix (stray tool calls are refused in Python).
        session_id: Session id for routing/caching.
        transcript: Optional session transcript.
        agent: Agent name for transcript logging.
        context: The conversation's tracker: compacts first if needed and records
            this completion's size.

    Returns:
        A concise chat reply referencing `url`.
    """
    messages.append({"role": "user", "content": OVERFLOW_PASTE_PROMPT.format(url=url)})
    on_retry = (
        (lambda attempt, max_attempts, wait_s, reason: transcript.event(
            "retry",
            agent=agent,
            attempt=attempt,
            max_attempts=max_attempts,
            wait_s=round(wait_s, 2),
            reason=reason,
        ))
        if transcript is not None else None
    )
    try:
        if context is not None:
            __ = await context.ensure_room(
                client, messages, model=model, tools=tools, session_id=session_id,
                transcript=transcript, trigger="overflow", on_retry=on_retry,
            )
        completion = await complete_text_only(
            client,
            model=model,
            messages=messages,
            tools=tools,
            session_id=session_id,
            transcript=transcript,
            agent=agent,
            context=context,
            trigger="overflow",
            on_retry=on_retry,
        )
        summary = "" if completion.tool_calls else (completion.content or "").strip()
    except Exception:
        logger.warning("Overflow paste summary turn failed; falling back to default link reply", exc_info=True)
        summary = ""
    if not summary:
        return f"Full answer was too long for chat — read it here: {url}"
    if url not in summary:
        summary = f"{summary} {url}"
    return summary


async def summarize_overflow_paste(
    client: OpenCodeClient,
    *,
    model: str,
    messages: list[dict[str, Any]],
    full_text: str,
    paste: Any,
    title: str,
    tools: list[Tool] | None = None,
    session_id: str | None = None,
    transcript: Transcript | None = None,
    agent: str = "agent",
    context: ContextTracker | None = None,
) -> tuple[str, str | None]:
    """Upload an oversized answer to a paste and ask the model for a short reply pointing to it.

    Args:
        client: The OpenCode client.
        model: The model id.
        messages: The conversation history (already ending with the model's oversized reply).
        full_text: The full uncut answer to upload.
        paste: Async callable `(title, content, markdown) -> url | None`.
        title: Title for the paste (truncated to 80 characters for BorkedBin).
        tools: Optional tool definitions from the conversation, kept with `tool_choice="auto"`
            to preserve the prompt KV cache prefix.
        session_id: Session id for routing/caching.
        transcript: Optional session transcript.
        agent: Agent name for transcript logging.
        context: The conversation's tracker, passed to `summarize_overflow_reply`.

    Returns:
        `(reply_text, paste_url)` — if paste upload fails, returns `(full_text, None)`.
    """
    short_title = title[:80]
    try:
        url = await paste(short_title, full_text, True)
    except Exception:
        logger.warning("Auto-overflow paste upload failed", exc_info=True)
        return full_text, None
    if not url:
        return full_text, None
    if transcript is not None:
        transcript.side_effect("paste", title=short_title, url=url, auto_overflow=True, agent=agent)
    summary = await summarize_overflow_reply(
        client,
        model=model,
        messages=messages,
        url=url,
        tools=tools,
        session_id=session_id,
        transcript=transcript,
        agent=agent,
        context=context,
    )
    return summary, url
