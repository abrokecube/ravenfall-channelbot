"""Polite async HTTP fetcher for the Ravenfall wiki.

Uses the bot's shared ``get_session()`` from ``bot.clients.session`` (never
creates its own ``ClientSession``), sends one request at a time with at least
one second between requests, and retries transient errors (connection errors,
timeouts, HTTP 429 and 5xx) with exponential backoff. No on-disk HTML cache is
kept.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

import aiohttp

from bot.clients.session import get_session

DEFAULT_BASE = "https://www.ravenfall.stream"
DEFAULT_DELAY = 1.0
DEFAULT_TIMEOUT = 60.0
DEFAULT_USER_AGENT = "ravenfall-channelbot/1.0"


class FetchError(RuntimeError):
    """Raised when a wiki page could not be fetched.

    Attributes:
        status_code: HTTP status code if the server replied, else ``None``.
    """

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code

    @property
    def is_transient(self) -> bool:
        """Whether the failure indicates a server/network issue rather than a missing page."""
        return self.status_code is None or self.status_code == 429 or self.status_code >= 500


class AsyncWikiFetcher(Protocol):
    """Protocol for async wiki HTML fetchers (allows fakes in tests)."""

    async def get(self, path: str) -> str:
        """Fetch raw HTML for a wiki path."""
        ...


class WikiFetcher:
    """Polite async HTTP fetcher over ``bot.clients.session.get_session()``.

    Args:
        base_url: Wiki origin URL, e.g. ``https://www.ravenfall.stream``.
        user_agent: ``User-Agent`` header sent with each request.
        delay: Minimum seconds between consecutive HTTP requests (default 1.0).
        timeout: Per-request timeout in seconds.
        retries: Retry attempts after the initial request on transient failures.
        backoff_base: Exponential backoff base in seconds (``base ** (attempt + 1)``).
        backoff_max: Maximum backoff sleep in seconds.
        sleep: Async sleep callable (replaceable in tests).
        clock: Monotonic clock callable (replaceable in tests).
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        delay: float = DEFAULT_DELAY,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = 5,
        backoff_base: float = 2.0,
        backoff_max: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or DEFAULT_USER_AGENT
        self.delay = max(0.0, float(delay))
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self.backoff_base = float(backoff_base)
        self.backoff_max = float(backoff_max)
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self._lock = asyncio.Lock()

    def url_for(self, path: str) -> str:
        """Resolve a root-relative path or full URL against ``base_url``.

        Args:
            path: Absolute URL or path such as ``/wiki/Armor``.

        Returns:
            Full HTTP(S) URL.
        """
        if path.startswith(("http://", "https://")):
            return path
        return self.base_url + (path if path.startswith("/") else "/" + path)

    async def get(self, path: str) -> str:
        """Fetch the HTML of one wiki page, politely and with retries.

        Args:
            path: Root-relative wiki path or absolute URL.

        Returns:
            Decoded HTML text.

        Raises:
            FetchError: On non-retryable 4xx responses or after exhausting retries.
        """
        url = self.url_for(path)
        return await self._get_with_backoff(url)

    async def _get_with_backoff(self, url: str) -> str:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en",
        }
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        last_error: Exception | None = None

        for attempt in range(self.retries + 1):
            async with self._lock:
                if self._last_request is not None and self.delay > 0:
                    elapsed = self._clock() - self._last_request
                    if elapsed < self.delay:
                        await self._sleep(self.delay - elapsed)
                self._last_request = self._clock()

                try:
                    async with get_session().get(url, headers=headers, timeout=timeout) as response:
                        status = response.status
                        if 200 <= status < 400:
                            return await response.text()
                        if 400 <= status < 500 and status != 429:
                            raise FetchError(f"{url} returned HTTP {status}", status_code=status)
                        last_error = FetchError(f"{url} returned HTTP {status}", status_code=status)
                except FetchError:
                    raise
                except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                    last_error = exc

            if attempt < self.retries:
                backoff = min(self.backoff_max, self.backoff_base ** (attempt + 1))
                await self._sleep(backoff)

        status = last_error.status_code if isinstance(last_error, FetchError) else None
        raise FetchError(
            f"could not fetch {url} after {self.retries + 1} attempts: {last_error}",
            status_code=status,
        )
