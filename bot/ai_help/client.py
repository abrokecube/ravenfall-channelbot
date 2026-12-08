"""OpenCode Go and Zen clients (OpenAI-compatible chat completions with tool calling) and the agent loop.

A model names its provider: `go/<model>` or `zen/<model>`, optionally followed by
`#<reasoning_effort>`. `OpenCodeClient` sends each request to that provider's
`ProviderClient`. Both providers use the same API key.

Requests go through `get_session()`, which keeps one aiohttp session per event loop:
commands run on twitchAPI's loops, the researcher and sync worker on the main one.

Short-term rate limits (HTTP 429 without a long-term quota message), overloads,
5xx responses, timeouts, and connection errors are retried with exponential backoff
up to 5 total attempts before failing. Long-term quota errors (HTTP 429 mentioning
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
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from typing import Any

import aiohttp

from bot.ai_help.compaction import NO_TOOLS_ERROR, CompactionTrigger, ContextTracker
from bot.ai_help.errors import AiClientError, AiUnavailableError, QuotaExceededError
from bot.ai_help.transcript import CURRENT_TOOL_CALL, ToolCallScope, Transcript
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
    "Your previous reply is too long for Twitch chat. Put the full answer into the `document` tool "
    "using action='write' with a clear, descriptive title and clean Markdown formatting "
    "(headings, short bullet lists, pipe tables where helpful; always put a blank line before lists "
    "and tables; plain player-friendly language, no raw HTML). Then reply with plain text only "
    "(no more tool calls): one short headline sentence (under 200 characters) plus {{document_url}}."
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
    """
    if transcript is None:
        return
    transcript.add_usage(usage, count_step=count_step)
    transcript.llm_usage(
        agent, model, usage,
        tool_choice=(tool_choice or "auto") if tools else None,
        session_id=session_id,
    )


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


class ProviderClient:
    """Async client for one OpenCode provider's chat completions endpoint (Go or Zen).

    Takes model ids without the provider prefix. `OpenCodeClient` adds the routing.

    Args:
        api_key: The OpenCode API key.
        base_url: The endpoint up to `/v1`.
        user_agent: The User-Agent sent with every request.
        breaker: This provider's quota circuit breaker.
        request_timeout: Seconds one HTTP request may take before it's retried.
        max_retries: Retries after a retryable failure (default 4 -> 5 total attempts).
        retry_backoff: Base seconds before the first retry for non-rate-limit errors; doubles after each.
        rate_limit_backoff: Backoff schedule in seconds for short-term rate limits/overloads.
        sleep: Async sleep callable, replaceable in tests.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str,
        user_agent: str,
        *,
        breaker: CircuitBreaker | None = None,
        request_timeout: float = 120,
        max_retries: int = DEFAULT_MAX_ATTEMPTS - 1,
        retry_backoff: float = 2.0,
        rate_limit_backoff: tuple[float, ...] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        name: str = "OpenCode",
    ):
        self.name = name
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent
        self.breaker = breaker or CircuitBreaker()
        self.request_timeout = request_timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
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
    ) -> Completion:
        """Runs one chat completion with automatic retries on transient and rate-limit errors.

        Args:
            model: The model id.
            messages: The conversation so far.
            tools: Tools the model may call, or None for a plain answer.
            tool_choice: Overrides `"auto"` when `tools` are supplied (e.g. `"none"`).
            session_id: A stable id per session, for routing and prompt caching.
            request_timeout: Overrides the per-request timeout.
            max_retries: Overrides the per-request retry count.
            on_retry: Optional callback `(attempt, max_attempts, wait_s, reason)` invoked before sleeping.

        Returns:
            The completion.

        Raises:
            AiUnavailableError: The circuit breaker is open.
            QuotaExceededError: The provider refused for quota or exhausted rate-limit retries.
            AiClientError: Anything else went wrong after the retries.
        """
        model_name, reasoning_effort = split_model_spec(model)
        payload: dict[str, Any] = {"model": model_name, "messages": messages}
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort
        if tools:
            payload["tools"] = [tool.schema() for tool in tools]
            payload["tool_choice"] = tool_choice or "auto"
        timeout = aiohttp.ClientTimeout(total=request_timeout or self.request_timeout)
        retries = self.max_retries if max_retries is None else max_retries
        max_attempts = retries + 1
        last_error: Exception | None = None
        for attempt in range(max_attempts):
            wait = self.breaker.retry_after()
            if wait > 0:
                raise AiUnavailableError(f"AI help is cooling down for {int(wait)}s")
            try:
                request = get_session().post(
                    f"{self.base_url}/chat/completions",
                    json=payload,
                    headers=self._headers(session_id),
                    timeout=timeout,
                )
                async with request as response:
                    body = await response.text()
                    status = response.status
                    headers = response.headers
            except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                last_error = e
                if attempt < retries:
                    delay = self._retry_wait(attempt, rate_limited=False)
                    logger.warning(
                        "%s request failed (attempt %d/%d): %r; retrying in %.1fs",
                        self.name, attempt + 1, max_attempts, e, delay,
                    )
                    if on_retry is not None:
                        on_retry(attempt + 1, max_attempts, delay, repr(e))
                    if delay > 0:
                        await self._sleep(delay)
                    continue
                raise AiClientError(f"{self.name} request failed: {e!r}") from e

            if status >= 400:
                err_obj, msg, etype = _parse_error_payload(body)
                retry_after = _parse_retry_after(headers, err_obj)
                if _is_hard_quota_error(status, body, etype, msg, retry_after):
                    self.breaker.trip(max(QUOTA_BACKOFF_SECONDS, retry_after))
                    raise QuotaExceededError(f"HTTP {status}: {body[:200]}")
                if status in REFUSED_STATUS or "deprecated" in etype.lower():
                    raise AiClientError(f"HTTP {status}: {body[:300]}")
                rate_limited = _is_rate_limited(status, etype, msg, retry_after)
                if rate_limited or status >= 500 or status == 408:
                    last_error = (
                        QuotaExceededError(f"HTTP {status}: {body[:200]}")
                        if status == 429 else AiClientError(f"HTTP {status}: {body[:200]}")
                    )
                    if attempt < retries:
                        delay = self._retry_wait(attempt, rate_limited=rate_limited, retry_after=retry_after)
                        logger.warning(
                            "%s returned %d (attempt %d/%d%s); retrying in %.1fs",
                            self.name, status, attempt + 1, max_attempts, f", {etype}" if etype else "", delay,
                        )
                        if on_retry is not None:
                            reason = f"HTTP {status}: {etype or msg[:120]}"
                            on_retry(attempt + 1, max_attempts, delay, reason)
                        if delay > 0:
                            await self._sleep(delay)
                        continue
                    if status == 429:
                        if retries > 0:
                            self.breaker.trip()
                        raise QuotaExceededError(f"HTTP {status}: {body[:200]}")
                    raise AiClientError(f"HTTP {status}: {body[:200]}")
                raise AiClientError(f"HTTP {status}: {body[:300]}")

            try:
                data = json.loads(body)
                choice = data["choices"][0]
                message = choice["message"]
            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
                last_error = AiClientError(f"Unexpected response: {body[:300]}")
                if attempt < retries:
                    delay = self._retry_wait(attempt, rate_limited=False)
                    logger.warning(
                        "%s returned unexpected response (attempt %d/%d); retrying in %.1fs",
                        self.name, attempt + 1, max_attempts, delay,
                    )
                    if on_retry is not None:
                        on_retry(attempt + 1, max_attempts, delay, f"unexpected response: {type(e).__name__}")
                    if delay > 0:
                        await self._sleep(delay)
                    continue
                raise AiClientError(f"Unexpected response: {body[:300]}") from e

            content = message.get("content") or ""
            if isinstance(content, list):
                content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
            tool_calls = _parse_tool_calls(message)
            clean: dict[str, Any] = {"role": "assistant", "content": content or None}
            if message.get("tool_calls"):
                clean["tool_calls"] = message["tool_calls"]
            if message.get("reasoning_content"):
                clean["reasoning_content"] = message["reasoning_content"]
            return Completion(
                content=content,
                tool_calls=tool_calls,
                message=clean,
                usage=_parse_usage(data.get("usage")),
                finish_reason=choice.get("finish_reason"),
            )
        raise AiClientError(f"{self.name} request failed: {last_error!r}")


class OpenCodeClient:
    """Sends each request to the provider its model names (`go/...` or `zen/...`).

    Every agent gets this client and passes full model specs. Each provider keeps
    its own circuit breaker.

    Args:
        providers: A `ProviderClient` for each provider name in `PROVIDERS`.
    """

    def __init__(self, providers: Mapping[str, ProviderClient]):
        self.providers = dict(providers)

    @classmethod
    def from_settings(
        cls,
        api_key: str,
        user_agent: str,
        *,
        go_base_url: str = PROVIDER_BASE_URLS["go"],
        zen_base_url: str = PROVIDER_BASE_URLS["zen"],
    ) -> OpenCodeClient:
        """Build a client for Go and Zen on one API key."""
        return cls({
            "go": ProviderClient(api_key, go_base_url, user_agent, name="OpenCode Go"),
            "zen": ProviderClient(api_key, zen_base_url, user_agent, name="OpenCode Zen"),
        })

    def check_model(self, model: str) -> str | None:
        """Why this client can't serve `model`, or None if it can."""
        try:
            provider, _ = split_provider(model)
        except ValueError as e:
            return str(e)
        if provider not in self.providers:
            return f"provider {provider!r} isn't set up"
        return None

    def provider_for(self, model: str) -> ProviderClient:
        """The provider client for a model spec.

        Raises:
            AiClientError: The model names no provider, or one that isn't set up.
        """
        problem = self.check_model(model)
        if problem is not None:
            raise AiClientError(problem)
        return self.providers[split_provider(model)[0]]

    def breaker_for(self, model: str) -> CircuitBreaker:
        """The circuit breaker of the provider that serves `model`."""
        return self.provider_for(model).breaker

    def cooldowns(self) -> dict[str, int]:
        """Seconds left on each provider's circuit breaker, for the ones cooling down."""
        return {
            name: int(wait)
            for name, client in self.providers.items()
            if (wait := client.breaker.retry_after()) > 0
        }

    async def complete(self, *, model: str, **kwargs: Any) -> Completion:
        """Runs one chat completion on the model's provider. Takes `ProviderClient.complete`'s arguments."""
        client = self.provider_for(model)
        return await client.complete(model=split_provider(model)[1], **kwargs)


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
    "memory_save", "memory_update", "memory_delete",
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
        return await _agent_loop(
            client, model=model, messages=messages, tools=tools, max_steps=max_steps, session_id=session_id,
            transcript=transcript, agent=agent, final_turn_prompt=final_turn_prompt, drain_steer=drain_steer,
            steps_per_steer=steps_per_steer, max_total_steps=max_total_steps,
            on_steer_delivered=on_steer_delivered, store=store, inject_notices=inject_notices,
            tracker=tracker,
        )
    finally:
        TOOL_RESULTS.reset(token)


def _note_context(transcript: Transcript | None, agent: str, tracker: ContextTracker, usage: Usage) -> None:
    """Records the conversation's size after a completion, next to its compaction limit."""
    if transcript is not None and usage.prompt_tokens > 0:
        transcript.note_context(agent, usage.prompt_tokens + usage.completion_tokens, tracker.limit)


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
            tool_choice=None, session_id=session_id,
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
        messages.append({"role": "user", "content": _format_steer_message(steers)})
        if on_steer_delivered is not None:
            on_steer_delivered(steers)
        step_limit = min(hard_cap, step_limit + max(0, steps_per_steer))
        if transcript is not None:
            transcript.event(
                "steer_delivered",
                agent=agent,
                count=len(steers),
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
                tool_choice=None, session_id=session_id,
            )
            messages.append(completion.message)
            tracker.observe(messages, completion.usage)
            _note_context(transcript, agent, tracker, completion.usage)
            if not completion.tool_calls:
                if _inject_steers():
                    continue
                return completion.content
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
    """Ask the model to format an oversized chat reply into the `document` tool in Markdown.

    Keeps the full `tools` list unchanged to preserve the prompt KV cache, but only executes
    calls to `doc_tool` (other tool calls return an error without side effects).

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
        The short chat headline reply (possibly `""` if the headline turn failed after the
        document was written), or `None` if the model did not write a formatted document.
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
            tool_choice=None, session_id=session_id,
        )
        messages.append(completion.message)
        if context is not None:
            context.observe(messages, completion.usage)
            _note_context(transcript, agent, context, completion.usage)
    except Exception:
        logger.warning("Overflow document formatting turn failed (%s)", agent, exc_info=True)
        return None

    if not completion.tool_calls:
        return None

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
