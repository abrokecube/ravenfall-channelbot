"""Client for the game's HTTP query API.

The bot asks a town through `TownQuery` (`townquery.py`), which shares, caches and
paces these requests. This module only sends one.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import aiohttp

from .session import get_session

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class QueryOutcome:
    """What came of one request.

    `unanswered` means the game didn't answer the query: the connection failed,
    the request timed out, or (since v0.9.8.3a) its main thread didn't get to the
    query within 5 s. A bad query or a garbled reply still came from a running
    game, so it isn't unanswered.
    """

    value: Any = None
    error: str | None = None
    unanswered: bool = False
    timed_out: bool = False
    exception: BaseException | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def log_outcome(base_url: str, outcome: QueryOutcome, suppress_timeout_error: bool = False) -> None:
    """Logs a failed query. `suppress_timeout_error` keeps timeouts quiet, not other errors."""
    if outcome.ok or (outcome.timed_out and suppress_timeout_error):
        return
    if outcome.timed_out and outcome.error == "timeout":
        logger.error(f"Timeout fetching Ravenfall query from {base_url}")
    elif outcome.value is not None:
        logger.error(f"Ravenfall query failed at {base_url}: {outcome.error}")
    else:
        logger.error(f"Error fetching Ravenfall query from {base_url}: {outcome.error}", exc_info=outcome.exception)


class QueryClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    async def request(self, query: str, timeout: float) -> QueryOutcome:
        """Sends one query such as `select * from session`. Never raises, and logs nothing.

        The game answers a failed query with a 200 and a JSON string, the
        error. Since v0.9.8.3a that includes a query its main thread didn't
        get to within 5 s, so a string counts as a failure too.
        """
        try:
            request = get_session().get(f"{self.base_url}/{query}", timeout=aiohttp.ClientTimeout(total=timeout))
            async with request as response:
                result = await response.json()
        except asyncio.TimeoutError:
            return QueryOutcome(error="timeout", unanswered=True, timed_out=True)
        except aiohttp.ClientConnectorError as e:
            return QueryOutcome(error=str(e), unanswered=True)
        except (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError) as e:
            return QueryOutcome(error=repr(e), unanswered=True)
        except Exception as e:
            return QueryOutcome(error=repr(e), exception=e)
        if isinstance(result, str):
            timed_out = "TimeoutException" in result
            error = result.splitlines()[0][:300] if result else "(empty)"
            return QueryOutcome(value=result, error=error, unanswered=timed_out, timed_out=timed_out)
        return QueryOutcome(value=result)

    async def get(self, query: str, timeout: float = 5, suppress_timeout_error: bool = False) -> Any:
        """Runs a query and returns its result, or None on every failure (which it logs)."""
        outcome = await self.request(query, timeout)
        log_outcome(self.base_url, outcome, suppress_timeout_error)
        return outcome.value if outcome.ok else None
