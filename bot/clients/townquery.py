"""One town's game queries, shared by everything in the bot that asks.

Since v0.9.8.3a a town's query server is easy to overload:

- its listener takes the next request only once it has answered the last, so a
  town works through queries one at a time;
- each query runs on the game's main thread and gives up after 5 s, but one that
  gave up still runs later, and so does one whose client stopped waiting;
- each query reads its table again for every row, so `players` costs rows², and a
  `where` filters only after reading every row.

So `TownQuery`:

- sends at most one request to its town at a time. Essential requests (health,
  login and version checks) go before the others waiting;
- shares one request between callers asking the same query (single-flight), and
  keeps each answer for a few seconds (`TABLE_MAX_AGE`);
- waits `REQUEST_TIMEOUT`, longer than the game's 5 s, so the game answers each
  request rather than working on queries nobody waits for;
- backs off when the town stops answering: after a request goes unanswered, only
  essential requests go out until the backoff ends (2 s, doubling up to 30 s);
- sends only essential requests while `paused()` (the town is restarting or shut
  down);
- keeps how long each of the town's recent freezes lasted (`recent_freezes`): from
  the first unanswered request to the answer that ends the run, leaving out those
  that began or ended while paused. Freezes shorter than `REQUEST_TIMEOUT` aren't
  seen. `bot/freezewatch.py` restarts a game whose freezes have grown too long.

A query that isn't sent fails like an unanswered one, with None.

Freshness: by default a caller takes the answer to a request sent within the
table's `TABLE_MAX_AGE`. `max_age` changes that, `newer_than` (a `time.monotonic()`)
asks for a request sent after then, and `fresh=True` for one sent after the call. A
request still waiting its turn counts as fresh, since it hasn't been sent yet.

Everything runs on one event loop: the one `bind()` was called on, or the first to
use it. The bot runs commands on other loops (twitchAPI gives chat and each EventSub
websocket its own), so calls from those are handed to it.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from .query import QueryClient, log_outcome

logger = logging.getLogger(__name__)

# Longer than the game's 5 s main-thread limit, so the game answers (with a
# TimeoutException if it must) before the bot gives up on it.
REQUEST_TIMEOUT = 10.0

# How long an answer stays good enough for callers that don't ask for fresher, by table.
DEFAULT_MAX_AGE = 2.0
TABLE_MAX_AGE: dict[str, float] = {
    "dungeon": 1.5,
    "raid": 1.5,
    "session": 5.0,
    "multiplier": 5.0,
    "ferry": 5.0,
    "ravebridge": 5.0,
    "mangrove": 5.0,
    "streamquest": 2.0,
    "players": 10.0,
    "tower": 10.0,
    "bounties": 10.0,
    "village": 30.0,
}

BACKOFF_BASE = 2.0
BACKOFF_MAX = 30.0

# How long a call from another event loop waits for the owning loop at most, if
# it gave no timeout. Only a stopped owning loop takes that long.
FOREIGN_LOOP_WAIT = 120.0

# How many of the town's last freezes `recent_freezes` keeps.
FREEZES_KEPT = 20

# Reading `meters` (v0.9.8.3a) grows a row cache on each query and freezes the game.
FORBIDDEN_TABLES = frozenset({"meters"})

_TABLE = re.compile(r"\bfrom\s+([a-z_][a-z0-9_]*)", re.IGNORECASE)


def query_table(query: str) -> str | None:
    """The table a query reads, lowercased, or None if it names none."""
    match = _TABLE.search(query)
    return match[1].lower() if match else None


def normalize_query(query: str) -> str:
    return " ".join(query.split())


@dataclass(frozen=True)
class Answer:
    """A query's result. `value` is None unless `ok`; `sent_at` is None if nothing was sent."""

    value: Any = None
    sent_at: float | None = None
    ok: bool = False


NO_ANSWER = Answer()


class _Request:
    """One request, queued or sent, that callers asking the same query share."""

    __slots__ = ("query", "essential", "log_timeouts", "sent_at", "task", "waiter")

    def __init__(self, query: str, essential: bool, log_timeouts: bool):
        self.query = query
        self.essential = essential
        self.log_timeouts = log_timeouts
        self.sent_at: float | None = None
        self.task: asyncio.Task[Answer] | None = None
        self.waiter: asyncio.Future[None] | None = None


class TownQuery:
    def __init__(
        self,
        client: QueryClient,
        name: str = "",
        *,
        paused: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client = client
        self.name = name or client.base_url
        self._paused = paused
        self._clock = clock
        self._loop: asyncio.AbstractEventLoop | None = None
        self._reset()

    def _reset(self) -> None:
        self._cache: dict[str, Answer] = {}
        self._pending: dict[str, _Request] = {}
        self._waiters: deque[_Request] = deque()
        self._busy = False
        # Unanswered requests in a row, and when the town may be asked again.
        self.failures = 0
        self.retry_at = 0.0
        self.failing_since: float | None = None
        # Whether the town was paused when it stopped answering
        self._failing_paused = False
        # (time it ended, seconds) of the town's last freezes, oldest first
        self.freezes: deque[tuple[float, float]] = deque(maxlen=FREEZES_KEPT)
        # time.monotonic() at which the last request the game answered was sent
        self.last_answer: float | None = None
        self.requests_sent = 0

    def bind(self) -> None:
        """Makes the running loop the one every query runs on."""
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            self._loop = loop
            self._reset()

    def invalidate(self) -> None:
        """Forgets every answer and freeze, for example once the game has restarted."""
        self._cache.clear()
        self.freezes.clear()

    def recent_freezes(self, seconds: float) -> list[float]:
        """How long each freeze that ended in the last `seconds` lasted, oldest first."""
        since = self._clock() - seconds
        return [length for ended, length in self.freezes if ended >= since]

    def cached(self, query: str) -> Answer | None:
        """The last answer to `query`, however old, without sending anything. None if there is none."""
        return self._cache.get(normalize_query(query))

    def holding(self) -> bool:
        """Whether requests that aren't essential are held back now."""
        if self._clock() < self.retry_at:
            return True
        return self._is_paused()

    def _is_paused(self) -> bool:
        if self._paused is None:
            return False
        try:
            return bool(self._paused())
        except Exception:
            logger.warning(f"{self.name}: could not tell whether queries are paused", exc_info=True)
            return False

    async def get(self, query: str, **kwargs: Any) -> Any:
        """The query's result, or None if it failed or wasn't sent. Takes `fetch`'s arguments."""
        answer = await self.fetch(query, **kwargs)
        return answer.value if answer.ok else None

    async def fetch(
        self,
        query: str,
        *,
        max_age: float | None = None,
        newer_than: float | None = None,
        fresh: bool = False,
        essential: bool = False,
        timeout: float | None = None,
        suppress_timeout_error: bool = False,
    ) -> Answer:
        """The answer to `query`, shared with other callers. See the module's docstring.

        `timeout` is how long this caller waits; the request goes on for the
        others (and the cache) if it gives up.
        """
        owner = self._owner_loop()
        if owner is not None:
            call = functools.partial(
                self.fetch, query, max_age=max_age, newer_than=newer_than, fresh=fresh,
                essential=essential, timeout=timeout, suppress_timeout_error=suppress_timeout_error,
            )
            return await self._forward(owner, call, timeout)

        query = normalize_query(query)
        table = query_table(query)
        if table in FORBIDDEN_TABLES:
            logger.error(f"{self.name}: refused to query {table}, which freezes the game: {query}")
            return NO_ANSWER
        now = self._clock()
        if fresh:
            since = now
        else:
            since = now - (TABLE_MAX_AGE.get(table, DEFAULT_MAX_AGE) if max_age is None else max_age)
        if newer_than is not None:
            since = max(since, newer_than)

        cached = self._cache.get(query)
        if cached is not None and cached.sent_at >= since:
            return cached

        request = self._pending.get(query)
        if request is not None and (request.sent_at is None or request.sent_at >= since):
            if essential and not request.essential:
                self._promote(request)
            if not suppress_timeout_error:
                request.log_timeouts = True
        else:
            if not essential and self.holding():
                return NO_ANSWER
            request = _Request(query, essential, not suppress_timeout_error)
            request.task = asyncio.ensure_future(self._run(request))
            self._pending[query] = request

        try:
            if timeout is None:
                return await asyncio.shield(request.task)
            return await asyncio.wait_for(asyncio.shield(request.task), timeout)
        except asyncio.TimeoutError:
            return NO_ANSWER

    def _owner_loop(self) -> asyncio.AbstractEventLoop | None:
        """The loop to hand this call to, or None to run it on this one."""
        loop = asyncio.get_running_loop()
        owner = self._loop
        if owner is loop:
            return None
        if owner is None or owner.is_closed() or not owner.is_running():
            # First use, or the loop it ran on is gone (tests start a loop each)
            self._loop = loop
            self._reset()
            return None
        return owner

    async def _forward(self, owner: asyncio.AbstractEventLoop, call, timeout: float | None) -> Answer:
        try:
            future = asyncio.run_coroutine_threadsafe(call(), owner)
        except RuntimeError:  # the owning loop closed meanwhile
            return NO_ANSWER
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout or FOREIGN_LOOP_WAIT)
        except asyncio.TimeoutError:
            future.cancel()
            return NO_ANSWER

    async def _run(self, request: _Request) -> Answer:
        try:
            await self._acquire(request)
            try:
                if not request.essential and self.holding():
                    return NO_ANSWER
                request.sent_at = self._clock()
                self.requests_sent += 1
                outcome = await self.client.request(request.query, REQUEST_TIMEOUT)
            finally:
                self._release()
            self._note(outcome.unanswered, request.sent_at)
            log_outcome(self.client.base_url, outcome, suppress_timeout_error=not request.log_timeouts)
            if not outcome.ok:
                return Answer(sent_at=request.sent_at)
            answer = Answer(outcome.value, request.sent_at, True)
            cached = self._cache.get(request.query)
            if cached is None or cached.sent_at <= request.sent_at:
                self._cache[request.query] = answer
            return answer
        finally:
            if self._pending.get(request.query) is request:
                del self._pending[request.query]

    def _note(self, unanswered: bool, sent_at: float) -> None:
        """Keeps track of whether the town answers, and backs off when it doesn't."""
        now = self._clock()
        if not unanswered:
            if self.failures:
                length = now - self.failing_since
                logger.info(
                    f"{self.name}: the game answers queries again, after {self.failures} unanswered "
                    f"in {length:.0f} s"
                )
                # A restart or a shutdown isn't a freeze
                if not (self._failing_paused or self._is_paused()):
                    self.freezes.append((now, length))
            self.failures = 0
            self.retry_at = 0.0
            self.failing_since = None
            self._failing_paused = False
            self.last_answer = sent_at
            return
        self.failures += 1
        if self.failing_since is None:
            self.failing_since = sent_at
            self._failing_paused = self._is_paused()
        delay = min(BACKOFF_MAX, BACKOFF_BASE * 2 ** (self.failures - 1))
        self.retry_at = now + delay
        if self.failures == 1 or delay < BACKOFF_MAX or self.failures % 10 == 0:
            logger.warning(
                f"{self.name}: query unanswered ({self.failures} in a row), "
                f"holding back other queries for {delay:.0f} s"
            )

    async def _acquire(self, request: _Request) -> None:
        """Waits until no other request is in flight to the town. Essential requests go first."""
        if not self._busy:
            self._busy = True
            return
        waiter = asyncio.get_running_loop().create_future()
        request.waiter = waiter
        if request.essential:
            self._waiters.appendleft(request)
        else:
            self._waiters.append(request)
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled():
                self._release()  # it had been given the turn: pass it on
            else:
                try:
                    self._waiters.remove(request)
                except ValueError:
                    pass
            raise
        finally:
            request.waiter = None

    def _release(self) -> None:
        while self._waiters:
            request = self._waiters.popleft()
            if request.waiter is not None and not request.waiter.done():
                request.waiter.set_result(None)
                return
        self._busy = False

    def _promote(self, request: _Request) -> None:
        request.essential = True
        if request.waiter is None or request.waiter.done():
            return
        try:
            self._waiters.remove(request)
        except ValueError:
            return
        self._waiters.appendleft(request)
