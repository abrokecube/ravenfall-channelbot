"""OpenCode Go client (OpenAI-compatible chat completions with tool calling) and the agent loop.

Requests go through `get_session()`, which keeps one aiohttp session per event loop:
commands run on twitchAPI's loops, the researcher and sync worker on the main one.

Quota errors (HTTP 429, or 402/403 mentioning quota) open a process-wide circuit
breaker for five minutes, so a spent allowance isn't hammered from every town.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any

import aiohttp

from bot.ai_help.transcript import Transcript
from bot.ai_help.types import Completion, Tool, ToolCall, Usage
from bot.clients.session import get_session

logger = logging.getLogger(__name__)

QUOTA_BACKOFF_SECONDS = 300
MAX_TOOL_RESULT_CHARS = 12_000
SESSION_HEADER = "x-opencode-session"
FINAL_TURN_PROMPT = (
    "You have used all your tool calls. Do not call any more tools. "
    "Write your final answer now from what you already have."
)
OVERFLOW_PASTE_PROMPT = (
    "Your previous answer was too long for Twitch chat, so the full text has been uploaded to {url}. "
    "Write a short 1-sentence reply (under 250 characters) summarizing the answer and directing the "
    "user to {url}. Plain text only, no Markdown, never starting with '/' or '.', and don't @mention anyone."
)


class AiClientError(Exception):
    """The model couldn't be reached or gave a reply that can't be used."""


class QuotaExceededError(AiClientError):
    """The provider refused for quota or rate limits. The circuit breaker is open."""


class AiUnavailableError(AiClientError):
    """The circuit breaker is open, so no request was made."""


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
    if not raw:
        return Usage()
    details = raw.get("prompt_tokens_details") or {}
    return Usage(
        prompt_tokens=int(raw.get("prompt_tokens") or 0),
        completion_tokens=int(raw.get("completion_tokens") or 0),
        cached_tokens=int(details.get("cached_tokens") or raw.get("cached_tokens") or 0),
    )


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


def _looks_like_quota(status: int, body: str) -> bool:
    if status == 429:
        return True
    lowered = body.lower()
    return status in (402, 403) and any(word in lowered for word in ("quota", "limit", "allowance", "usage"))


class OpenCodeGoClient:
    """Async client for OpenCode Go's chat completions endpoint.

    Args:
        api_key: The OpenCode Go API key.
        base_url: The endpoint up to `/v1`.
        user_agent: The User-Agent sent with every request.
        breaker: The shared quota circuit breaker.
        request_timeout: Seconds one HTTP request may take before it's retried.
        max_retries: Retries after a timeout, connection error or 5xx.
        retry_backoff: Seconds before the first retry; doubles after each.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str,
        user_agent: str,
        *,
        breaker: CircuitBreaker | None = None,
        request_timeout: float = 120,
        max_retries: int = 2,
        retry_backoff: float = 2.0,
    ):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent
        self.breaker = breaker or CircuitBreaker()
        self.request_timeout = request_timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff

    def _headers(self, session_id: str | None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": self.user_agent,
            "Content-Type": "application/json",
        }
        if session_id:
            headers[SESSION_HEADER] = session_id
        return headers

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
    ) -> Completion:
        """Runs one chat completion.

        Args:
            model: The model id.
            messages: The conversation so far.
            tools: Tools the model may call, or None for a plain answer.
            tool_choice: Overrides `"auto"` when `tools` are supplied (e.g. `"none"`).
            session_id: A stable id per session, for routing and prompt caching.
            request_timeout: Overrides the per-request timeout.
            max_retries: Overrides the per-request retry count.

        Returns:
            The completion.

        Raises:
            AiUnavailableError: The circuit breaker is open.
            QuotaExceededError: The provider refused for quota.
            AiClientError: Anything else went wrong after the retries.
        """
        wait = self.breaker.retry_after()
        if wait > 0:
            raise AiUnavailableError(f"AI help is cooling down for {int(wait)}s")
        model_name, reasoning_effort = split_model_spec(model)
        payload: dict[str, Any] = {"model": model_name, "messages": messages}
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort
        if tools:
            payload["tools"] = [tool.schema() for tool in tools]
            payload["tool_choice"] = tool_choice or "auto"
        timeout = aiohttp.ClientTimeout(total=request_timeout or self.request_timeout)
        retries = self.max_retries if max_retries is None else max_retries
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            if attempt:
                await asyncio.sleep(min(self.retry_backoff * 2 ** (attempt - 1), 8))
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
            except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                last_error = e
                logger.warning("OpenCode Go request failed (attempt %d): %r", attempt + 1, e)
                continue
            if _looks_like_quota(status, body):
                self.breaker.trip()
                raise QuotaExceededError(f"HTTP {status}: {body[:200]}")
            if status >= 500:
                last_error = AiClientError(f"HTTP {status}: {body[:200]}")
                logger.warning("OpenCode Go returned %d (attempt %d)", status, attempt + 1)
                continue
            if status >= 400:
                raise AiClientError(f"HTTP {status}: {body[:300]}")
            try:
                data = json.loads(body)
                choice = data["choices"][0]
                message = choice["message"]
            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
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
        raise AiClientError(f"OpenCode Go request failed: {last_error!r}")


def _serialize_result(result: Any) -> str:
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    if len(text) > MAX_TOOL_RESULT_CHARS:
        text = text[:MAX_TOOL_RESULT_CHARS] + f"\n… (truncated {len(text) - MAX_TOOL_RESULT_CHARS} chars)"
    return text


async def _run_tool(tool_map: dict[str, Tool], call: ToolCall, transcript: Transcript | None, agent: str) -> str:
    started = time.monotonic()
    error: str | None = None
    tool = tool_map.get(call.name)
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
            result = {"error": f"Tool failed: {type(e).__name__}"}
            error = repr(e)
    if transcript is not None:
        transcript.tool_call(agent, call.name, call.arguments, result, time.monotonic() - started, error)
    return _serialize_result(result)


async def run_agent_loop(
    client: OpenCodeGoClient,
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[Tool],
    max_steps: int,
    session_id: str | None = None,
    transcript: Transcript | None = None,
    agent: str = "agent",
) -> str:
    """Lets the model call tools until it answers or runs out of steps.

    Tool calls from one turn run concurrently. After `max_steps` turns with tool
    calls the model gets one more turn without tools to write its answer.

    Args:
        client: The OpenCode Go client.
        model: The model id.
        messages: The system and user messages; the conversation is appended to it.
        tools: The tools on offer.
        max_steps: The most turns that may call tools.
        session_id: Sent with each request.
        transcript: Where tool calls and token use are recorded.
        agent: The agent's name in the transcript.

    Returns:
        The model's final text.
    """
    tool_map = {tool.name: tool for tool in tools}
    for _step in range(max_steps):
        completion = await client.complete(model=model, messages=messages, tools=tools, session_id=session_id)
        if transcript is not None:
            transcript.add_usage(completion.usage)
        messages.append(completion.message)
        if not completion.tool_calls:
            return completion.content
        results = await asyncio.gather(*(
            _run_tool(tool_map, call, transcript, agent) for call in completion.tool_calls
        ))
        for call, result in zip(completion.tool_calls, results):
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
    if transcript is not None:
        transcript.event("max_steps", agent=agent, max_steps=max_steps)
    messages.append({"role": "user", "content": FINAL_TURN_PROMPT})
    completion = await client.complete(model=model, messages=messages, tools=None, session_id=session_id)
    if transcript is not None:
        transcript.add_usage(completion.usage)
    messages.append(completion.message)
    return completion.content


async def summarize_overflow_paste(
    client: OpenCodeGoClient,
    *,
    model: str,
    messages: list[dict[str, Any]],
    full_text: str,
    paste: Any,
    title: str,
    session_id: str | None = None,
    transcript: Transcript | None = None,
    agent: str = "agent",
) -> tuple[str, str | None]:
    """Upload an oversized answer to a paste and ask the model for a short reply pointing to it.

    Args:
        client: The OpenCode Go client.
        model: The model id.
        messages: The conversation history (already ending with the model's oversized reply).
        full_text: The full uncut answer to upload.
        paste: Async callable `(title, content, markdown) -> url | None`.
        title: Title for the paste.
        session_id: Session id for routing/caching.
        transcript: Optional session transcript.
        agent: Agent name for transcript logging.

    Returns:
        `(reply_text, paste_url)` — if paste upload fails, returns `(full_text, None)`.
    """
    try:
        url = await paste(title[:100], full_text, True)
    except Exception:
        logger.warning("Auto-overflow paste upload failed", exc_info=True)
        return full_text, None
    if not url:
        return full_text, None
    if transcript is not None:
        transcript.side_effect("paste", title=title[:100], url=url, auto_overflow=True, agent=agent)
    messages.append({"role": "user", "content": OVERFLOW_PASTE_PROMPT.format(url=url)})
    try:
        completion = await client.complete(model=model, messages=messages, tools=None, session_id=session_id)
        if transcript is not None:
            transcript.add_usage(completion.usage)
        messages.append(completion.message)
        summary = (completion.content or "").strip()
    except Exception:
        logger.warning("Overflow paste summary turn failed; falling back to default link reply", exc_info=True)
        summary = ""
    if not summary:
        return f"Full answer was too long for chat — read it here: {url}", url
    if url not in summary:
        summary = f"{summary} {url}"
    return summary, url
