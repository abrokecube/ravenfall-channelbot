"""Each town's players for the site's live page (`/p/<town>`), every 10 s while
someone watches it.

The site tells the bot which towns its viewers have open (`sitepush.demand`).
For each, `PlayerFeed` runs the same queries as `!playerlist` (players,
multiplier, village, tower, mangrove, and the graphs from Prometheus: EXP, DPS, HPS,
coins, kills, rested time, total level, and each player's state, for the
graphs' event boundaries, and the town's own: players, EXP, where the players
are, EXP by skill and its events), builds
`playerlist.build_player_payload`, and publishes it on the `players` topic. A
town is polled at most once per `interval`, however many people watch it, and
stops being polled `grace` seconds after its last viewer leaves. The queries go
through `TownQuery` like every other, so a `players` answer another caller just
fetched is used again (`idle_points` asks for one up to 12 s old, so it shares
the feed's).

The feed hears demand change (`sitepush.add_demand_listener`) and polls a town
someone just opened, or a range someone just picked, right away; the tick every
`tick` seconds does the rest.

Only the `players` query decides whether a town is answering. The multiplier
and tower come from what the town's routines last read when they have it, the
village and multiplier fall back to the town's last answer, and the live graphs
come from Prometheus in parallel with the `players` query (with the last poll's
players), within `series_timeout`, falling back to what the graphs' caches
have. So a slow Prometheus or a missed one-row query never marks a town offline.

Viewers who pick a longer graph range demand `<town>@<seconds>` on
`players.history`; each demanded range is fetched from Prometheus (no game
queries) every `playerlist.history_refresh(range)` and published there, first
as soon as the town's first poll has its players.

While a town restarts, is shut down or doesn't answer, its last payload is
published again with `status` `offline` and a `reason`, so the page keeps the
last table and says why it's old.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, Mapping, Sequence

from . import playerlist, playerseries, sitepush
from .ravenfall import Character

if TYPE_CHECKING:
    from .ravenfallchannel import RFChannel
    from .ravenfallmanager import RFChannelManager

logger = logging.getLogger(__name__)

TOPIC = "players"
TOWNS_TOPIC = "players.towns"
# A town's longer graphs, key `<town>@<seconds>` (`playerlist.build_history_payload`).
HISTORY_TOPIC = "players.history"
INTERVAL_S = 10.0
GRACE_S = 30.0
TICK_S = 1.0
POLL_TIMEOUT_S = 30.0
# After a slow poll, the next one still waits this long.
MIN_GAP_S = 5.0
# A `players` answer this old will do (`TownQuery` shares it with other callers).
PLAYERS_MAX_AGE_S = 7.0
# A `mangrove` answer (v0.9.8.4a) this old will do for the header's banana island
# line, so `!event` and the restart checks share it.
MANGROVE_MAX_AGE_S = 10.0
# The live graphs' longest wait for Prometheus; after it, the cached graphs go out.
SERIES_TIMEOUT_S = 8.0
# Players whose graphs were fetched this recently aren't fetched again in the same poll.
SERIES_REUSE_S = 5.0
EXP_SERIES_S = 10 * 60
DPS_METRIC = playerseries.DPS_METRIC
HPS_METRIC = playerseries.HPS_METRIC
# A graph cache nobody has used for this long is dropped.
SERIES_IDLE_S = 30 * 60.0

# The graphs by kind, then character id: "exp" (EXP/second), "dps", "hps",
# "state" (the codes, `playerseries.STATE_CODE`, that mark where each player
# was) and `playerseries.PLAYER_KINDS` (coins/hour, kills/minute, rested
# seconds, total level).
GraphSeries = Dict[str, Dict[str, playerlist.ExpSeries]]
# The state codes' cache (`PlayerFeed._cache`).
STATE = "state"
# Each kind's cache key (`PlayerFeed._cache`): the metric for DPS and HPS.
GRAPH_CACHES = {"exp": "exp", "dps": DPS_METRIC, "hps": HPS_METRIC, "state": STATE,
                **{k: k for k in playerseries.PLAYER_KINDS}}
# The town's own graphs, under "town" in `GraphSeries` (by series name, see
# `playerseries.town_series_ids`), each kind in a cache of its own.
TOWN = "town"
TOWN_CACHE_PREFIX = "town:"
# Graphs whose short gaps (a game's loading freeze, `playerseries.bridge`) keep
# the value before them: codes, levels and counts. The others, rates, get a line.
HOLD_GRAPHS = frozenset({
    STATE, playerseries.LEVEL,
    *(TOWN_CACHE_PREFIX + k for k in (playerseries.TOWN_PLAYERS, playerseries.TOWN_EVENTS_KIND,
                                       playerseries.TOWN_MULT, playerseries.TOWN_PLACES)),
})
# Kinds only games with the combat columns (v0.9.8.3a) have.
COMBAT_KINDS = ("dps", "hps", playerseries.KILLS)
# How often each town's levels gained in the last day are read again, and
# again after a failed read.
LEVELS_REFRESH_S = 300.0
LEVELS_RETRY_S = 60.0


async def fetch_exp_series(
    characters: Iterable[Character], session: str, duration_s: int = EXP_SERIES_S, step_s: int = 20,
) -> Dict[str, playerlist.ExpSeries]:
    """Each character's EXP/second over the last `duration_s` (10 minutes), by character id.

    With a step over 30 s, each point is the average over its step. {} when Prometheus fails.
    """
    now = time.time()
    found = await playerseries.query_exp([c.id for c in characters], session, now - duration_s, now, step_s)
    return {i: playerseries.bridge(s, step_s) for i, s in (found or {}).items()}


async def fetch_combat_series(
    metric: str, characters: Iterable[Character], session: str, duration_s: int = EXP_SERIES_S, step_s: int = 20,
) -> Dict[str, playerlist.ExpSeries]:
    """Each character's `metric` (`DPS_METRIC` or `HPS_METRIC`, v0.9.8.3a games) over
    the last `duration_s` (10 minutes), by character id. {} when Prometheus fails."""
    now = time.time()
    found = await playerseries.query_combat(metric, [c.id for c in characters], session, now - duration_s, now, step_s)
    return {i: playerseries.bridge(s, step_s) for i, s in (found or {}).items()}


async def fetch_tower(channel: RFChannel, characters: Iterable[Character]) -> Mapping[str, Any] | None:
    """The tower climb, on games that have the tower (v0.9.8.3a); older games answer the query with an error."""
    if not any(c.has_tower_columns for c in characters):
        return None
    return await channel.get_tower()


async def _no_series() -> Dict[str, playerlist.ExpSeries]:
    return {}


def parse_history_key(key: str) -> tuple[str, int] | None:
    """`<town>@<seconds>` as (town, seconds), for the ranges beyond the payload's own; None otherwise."""
    town, _, seconds = str(key).partition("@")
    if not town or not seconds.isdigit():
        return None
    range_s = int(seconds)
    if range_s not in playerlist.GRAPH_RANGES[1:]:
        return None
    return town.lower(), range_s


def _extra(graphs: GraphSeries) -> Dict[str, Dict[str, playerlist.ExpSeries]]:
    """The `playerseries.PLAYER_KINDS` graphs, for the payloads' `extra_series`."""
    return {k: graphs.get(k) or {} for k in playerseries.PLAYER_KINDS}


def _only(series: Mapping[str, playerlist.ExpSeries], ids: set[str]) -> Dict[str, playerlist.ExpSeries]:
    return {i: s for i, s in series.items() if i in ids}


class PlayerFeed:
    """Publishes the watched towns' players to the site.

    Args:
        manager: The towns.
        publish: `sitepush.publish` (tests replace it).
        demand: The towns the site wants now (`sitepush.demand("players")`).
        enabled: Whether the site is on (`sitepush.enabled`).
        fetch: Builds a town's payload, or None when it doesn't answer.
        history_demand: The `<town>@<seconds>` graph ranges the site wants now.
        fetch_history: Builds a town's history for a range, or None when it has
            nothing yet (`fetch_history(key, channel, range_s)`).
        subscribe_demand: Adds a listener of demand changes and returns its
            removal (`sitepush.add_demand_listener`). The feed listens while
            started, and ticks as soon as the demand for `players` or
            `players.history` changes.
        series_timeout: The live graphs' longest wait for Prometheus.

    The history of a range is fetched every `playerlist.history_refresh(range)`
    while it is demanded, from Prometheus only, with the characters of the
    town's last poll.
    """

    def __init__(
        self,
        manager: RFChannelManager,
        *,
        publish: Callable[[str, str, Any], bool] | None = None,
        demand: Callable[[], Iterable[str]] | None = None,
        enabled: Callable[[], bool] | None = None,
        fetch: Callable[[RFChannel], Any] | None = None,
        history_demand: Callable[[], Iterable[str]] | None = None,
        fetch_history: Callable[[str, RFChannel, int], Any] | None = None,
        subscribe_demand: Callable[[sitepush.DemandListener], Callable[[], None]] | None = None,
        interval: float = INTERVAL_S,
        grace: float = GRACE_S,
        tick: float = TICK_S,
        poll_timeout: float = POLL_TIMEOUT_S,
        min_gap: float = MIN_GAP_S,
        series_timeout: float = SERIES_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.manager = manager
        self._publish = publish or sitepush.publish
        self._demand = demand or (lambda: sitepush.demand(TOPIC))
        self._enabled = enabled or sitepush.enabled
        self._fetch = fetch or self.fetch
        self._history_demand = history_demand or (lambda: sitepush.demand(HISTORY_TOPIC))
        self._fetch_history = fetch_history or self.fetch_history
        self._subscribe_demand = subscribe_demand or sitepush.add_demand_listener
        self.interval = interval
        self.grace = grace
        self.tick_s = tick
        self.poll_timeout = poll_timeout
        self.min_gap = min_gap
        self.series_timeout = series_timeout
        self.clock = clock
        self._last_demanded: dict[str, float] = {}
        self._next_due: dict[str, float] = {}
        self._polls: dict[str, asyncio.Task[None]] = {}
        self._last_good: dict[str, dict[str, Any]] = {}
        self._towns_published = False
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._wake_scheduled = False
        self.polls = 0
        self.wakeups = 0
        # The characters of each town's last poll, for its history.
        self._characters: dict[str, list[Character]] = {}
        # Each town's last multiplier and village, for when a query misses.
        self._multipliers: dict[str, Mapping[str, Any]] = {}
        self._villages: dict[str, Mapping[str, Any]] = {}
        self._hist_last_demanded: dict[str, float] = {}
        self._hist_next_due: dict[str, float] = {}
        self._hist_polls: dict[str, asyncio.Task[None]] = {}
        self.history_polls = 0
        # (town, metric, range) -> its graphs, refreshed a few steps at a time
        self._series: dict[tuple[str, str, int], playerseries.SeriesCache] = {}
        # Each town's levels gained in the last day: (when read, by character id),
        # when it's next read, and the read running.
        self._levels: dict[str, tuple[float, dict[str, dict[str, int]]]] = {}
        self._levels_due: dict[str, float] = {}
        self._levels_tasks: dict[str, asyncio.Future[None]] = {}

    def towns(self) -> dict[str, RFChannel]:
        return {c.channel_name.lower(): c for c in self.manager.channels}

    def watched(self) -> list[str]:
        """The towns being polled now (watched, or within the grace period)."""
        return sorted(self._last_demanded)

    def start(self) -> None:
        """Starts the feed on the running loop and listens for demand changes."""
        if self._task is None or self._task.done():
            self._loop = asyncio.get_running_loop()
            if self._unsubscribe is None:
                self._unsubscribe = self._subscribe_demand(self._on_demand)
            self._task = asyncio.create_task(self._run(), name="player-feed")

    async def stop(self) -> None:
        unsubscribe, self._unsubscribe = self._unsubscribe, None
        if unsubscribe is not None:
            unsubscribe()
        tasks = [t for t in (self._task, *self._polls.values(), *self._hist_polls.values(),
                             *self._levels_tasks.values()) if t is not None]
        self._task = None
        self._polls.clear()
        self._hist_polls.clear()
        self._levels_tasks.clear()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _on_demand(self, topic: str, keys: frozenset[str]) -> None:
        """A demand change: tick soon on the feed's loop (once for a burst of changes)."""
        if topic not in (TOPIC, HISTORY_TOPIC):
            return
        loop = self._loop
        if self._task is None or loop is None or loop.is_closed() or self._wake_scheduled:
            return
        self._wake_scheduled = True
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        try:
            if running is loop:
                __ = loop.call_soon(self._wake)
            else:
                __ = loop.call_soon_threadsafe(self._wake)
        except RuntimeError:
            self._wake_scheduled = False  # The loop closed meanwhile

    def _wake(self) -> None:
        self._wake_scheduled = False
        if self._task is None:
            return
        self.wakeups += 1
        try:
            self.tick()
        except Exception:
            logger.exception("Player feed tick failed")

    async def _run(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:
                logger.exception("Player feed tick failed")
            await asyncio.sleep(self.tick_s)

    def tick(self) -> None:
        """Starts the polls that are due."""
        if not self._enabled():
            self._towns_published = False
            self._last_demanded.clear()
            self._next_due.clear()
            self._hist_last_demanded.clear()
            self._hist_next_due.clear()
            return
        towns = self.towns()
        if not self._towns_published:
            platforms = {name: list(c.link.platforms) for name, c in sorted(towns.items())}
            self._towns_published = (self._publish(TOWNS_TOPIC, "platforms", platforms)
                                     and self._publish(TOWNS_TOPIC, "all", sorted(towns)))
        now = self.clock()
        for key in set(self._demand()) & towns.keys():
            if key not in self._last_demanded:
                self._next_due[key] = now  # Someone just opened it: poll now.
            self._last_demanded[key] = now
        for key, last in list(self._last_demanded.items()):
            if now - last > self.grace or key not in towns:
                del self._last_demanded[key]
                self._next_due.pop(key, None)
                continue
            running = self._polls.get(key)
            if running is not None and not running.done():
                continue
            if now >= self._next_due.get(key, now):
                self._next_due[key] = now + self.interval
                self._polls[key] = asyncio.create_task(self._poll(key, towns[key]), name=f"player-feed-{key}")
        self._tick_history(towns, now)
        self._prune_series()

    def _prune_series(self) -> None:
        cutoff = time.monotonic() - SERIES_IDLE_S
        for key in [k for k, c in self._series.items() if c.last_used < cutoff]:
            del self._series[key]

    def _cache(self, town: str, session: str, metric: str, range_s: int, step_s: int) -> playerseries.SeriesCache:
        """The town's graph cache for `metric` over `range_s`, made on first use."""
        key = (town, metric, range_s)
        found = self._series.get(key)
        if found is None or found.step_s != step_s:
            if metric == "exp":
                def fetch(i, a, b):
                    return playerseries.query_exp(i, session, a, b, step_s)
            elif metric == STATE:
                def fetch(i, a, b):
                    return playerseries.query_state(i, session, a, b, step_s)
            elif metric in playerseries.PLAYER_KINDS:
                def fetch(i, a, b):
                    return playerseries.query_player(metric, i, session, a, b, step_s)
            elif metric.startswith(TOWN_CACHE_PREFIX):
                kind = metric[len(TOWN_CACHE_PREFIX):]

                def fetch(i, a, b):
                    return playerseries.query_town(kind, session, a, b, step_s)
            else:
                def fetch(i, a, b):
                    return playerseries.query_combat(metric, i, session, a, b, step_s)
            # A margin past the graph's window, which starts up to max(30, step)
            # before the range: every point in the window stays in each update,
            # so the site's deltas don't see a trimmed point as a change.
            margin = max(30, step_s) + 2 * step_s
            fill = playerseries.HOLD if metric in HOLD_GRAPHS else playerseries.LINEAR
            found = self._series[key] = playerseries.SeriesCache(fetch, range_s + margin, step_s, fill=fill)
        return found

    async def series(
        self, town: str, session: str, characters: Sequence[Character], range_s: int, step_s: int,
        *, reuse_s: float = 0.0,
    ) -> GraphSeries:
        """The town's graphs (`GraphSeries`) from its caches.

        DPS, HPS and kills only on games that have them (v0.9.8.3a). Players
        fetched within `reuse_s` seconds aren't fetched again (`SeriesCache.get`).
        """
        ids = [c.id for c in characters]
        has_combat = any(c.has_tower_columns for c in characters)
        kinds = list(GRAPH_CACHES)
        found, town_found = await asyncio.gather(
            asyncio.gather(*(
                self._cache(town, session, GRAPH_CACHES[k], range_s, step_s).get(ids, reuse_s=reuse_s)
                if has_combat or k not in COMBAT_KINDS else _no_series()
                for k in kinds
            )),
            asyncio.gather(*(
                self._cache(town, session, TOWN_CACHE_PREFIX + k, range_s, step_s).get(
                    playerseries.town_series_ids(k), reuse_s=reuse_s)
                for k in playerseries.TOWN_KINDS
            )),
        )
        graphs = dict(zip(kinds, found))
        graphs[TOWN] = {name: s for part in town_found for name, s in part.items()}
        return graphs

    def cached_series(self, town: str, characters: Sequence[Character], range_s: int) -> GraphSeries:
        """What the town's caches have for `characters` over `range_s`, without asking Prometheus."""
        ids = [c.id for c in characters]
        has_combat = any(c.has_tower_columns for c in characters)

        def cached(kind: str) -> Dict[str, playerlist.ExpSeries]:
            if kind in COMBAT_KINDS and not has_combat:
                return {}
            found = self._series.get((town, GRAPH_CACHES[kind], range_s))
            return found.cached(ids) if found is not None else {}

        graphs = {k: cached(k) for k in GRAPH_CACHES}
        town_graphs: Dict[str, playerlist.ExpSeries] = {}
        for k in playerseries.TOWN_KINDS:
            found = self._series.get((town, TOWN_CACHE_PREFIX + k, range_s))
            if found is not None:
                town_graphs.update(found.cached(playerseries.town_series_ids(k)))
        graphs[TOWN] = town_graphs
        return graphs

    async def live_series(
        self, town: str, session: str, characters: Sequence[Character], *, reuse_s: float = 0.0,
    ) -> tuple[GraphSeries, bool]:
        """The live 10 minute graphs, within `series_timeout`.

        Returns:
            The graphs (`GraphSeries`), and whether Prometheus answered in
            time. When it didn't, the graphs are the cached ones.
        """
        try:
            graphs = await asyncio.wait_for(
                self.series(town, session, characters, EXP_SERIES_S, 20, reuse_s=reuse_s), self.series_timeout)
        except TimeoutError:
            logger.warning("%s's live graphs took over %.0f s; sending the cached ones", town, self.series_timeout)
        except Exception:
            logger.warning("Couldn't get %s's live graphs; sending the cached ones", town, exc_info=True)
        else:
            return graphs, True
        return self.cached_series(town, characters, EXP_SERIES_S), False

    def _tick_history(self, towns: dict[str, RFChannel], now: float) -> None:
        for hkey in set(self._history_demand()):
            parsed = parse_history_key(hkey)
            if parsed is None or parsed[0] not in towns:
                continue
            if hkey not in self._hist_last_demanded:
                self._hist_next_due[hkey] = now
            self._hist_last_demanded[hkey] = now
        for hkey, last in list(self._hist_last_demanded.items()):
            town, range_s = parse_history_key(hkey) or ("", 0)
            if now - last > self.grace or town not in towns:
                del self._hist_last_demanded[hkey]
                self._hist_next_due.pop(hkey, None)
                continue
            running = self._hist_polls.get(hkey)
            if running is not None and not running.done():
                continue
            if now >= self._hist_next_due.get(hkey, now):
                self._hist_next_due[hkey] = now + playerlist.history_refresh(range_s)
                self._hist_polls[hkey] = asyncio.create_task(
                    self._poll_history(hkey, town, towns[town], range_s), name=f"player-history-{hkey}")

    def _wake_history(self, town: str) -> None:
        """Fetches the town's demanded history now: its first poll just brought its players."""
        if not self._enabled():
            return
        now = self.clock()
        woke = False
        for hkey in self._hist_last_demanded:
            parsed = parse_history_key(hkey)
            if parsed is None or parsed[0] != town:
                continue
            running = self._hist_polls.get(hkey)
            if running is None or running.done():
                self._hist_next_due[hkey] = now
                woke = True
        if woke:
            self._tick_history(self.towns(), now)

    async def _poll(self, key: str, channel: RFChannel) -> None:
        start = self.clock()
        self.polls += 1
        had_characters = self._characters.get(key) is not None
        payload: dict[str, Any] | None = None
        try:
            payload = await asyncio.wait_for(self._fetch(channel), self.poll_timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Couldn't get %s's players for the site", key, exc_info=True)
        finally:
            if key in self._next_due:
                self._next_due[key] = max(start + self.interval, self.clock() + self.min_gap)
        if payload is not None:
            self._last_good[key] = payload
        else:
            payload = self.offline_payload(key, channel)
        self._publish(TOPIC, key, payload)
        if not had_characters and self._characters.get(key) is not None:
            self._wake_history(key)

    async def _poll_history(self, hkey: str, town: str, channel: RFChannel, range_s: int) -> None:
        self.history_polls += 1
        payload: dict[str, Any] | None = None
        try:
            payload = await asyncio.wait_for(self._fetch_history(town, channel, range_s), self.poll_timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Couldn't get %s's graph history for the site", hkey, exc_info=True)
        if payload is None:
            # Nothing yet (the town's first poll hasn't come back): try again soon,
            # or as soon as that poll has the players (`_wake_history`).
            if hkey in self._hist_next_due:
                self._hist_next_due[hkey] = self.clock() + self.min_gap
            return
        self._publish(HISTORY_TOPIC, hkey, payload)

    async def fetch_history(self, town: str, channel: RFChannel, range_s: int) -> dict[str, Any] | None:
        """The town's graphs over `range_s`, or None before its first poll."""
        characters = self._characters.get(town)
        if characters is None:
            return None
        step = playerlist.history_step(range_s)
        graphs = await self.series(town, channel.channel_name, characters, range_s, step)
        return playerlist.build_history_payload(
            characters, graphs["exp"], graphs["dps"], graphs["hps"], range_s=range_s, step=step,
            state_series=graphs["state"], extra_series=_extra(graphs), town_series=graphs.get(TOWN))

    def offline_payload(self, key: str, channel: RFChannel) -> dict[str, Any]:
        """The last table (if any) marked offline, with why."""
        if channel.is_restarting():
            reason = "Town is restarting."
        elif channel in getattr(self.manager.town_shutdown, "held", ()):
            reason = "Town is shut down."
        else:
            reason = "Town is not responding."
        last = self._last_good.get(key)
        if last is not None:
            return {**last, "status": "offline", "reason": reason}
        return {
            "v": playerlist.PAYLOAD_VERSION, "status": "offline", "reason": reason, "town": channel.channel_name,
            "at": None, "header": {}, "count": 0, "columns": [], "rows": [],
        }

    async def _multiplier(self, channel: RFChannel, town: str) -> Mapping[str, Any]:
        """The multiplier the town's routine last read, else a query, else the town's last one ({} for 1x)."""
        multiplier = getattr(channel, "multiplier", None) or await channel.get_one_row("multiplier")
        if multiplier:
            self._multipliers[town] = multiplier
            return multiplier
        return self._multipliers.get(town, {})

    async def _village(self, channel: RFChannel, town: str) -> Mapping[str, Any]:
        """The town's village row, else its last one, else {}."""
        village = await channel.get_one_row("village")
        if village is not None:
            self._villages[town] = village
            return village
        return self._villages.get(town, {})

    async def _tower(self, channel: RFChannel, characters: Sequence[Character]) -> Mapping[str, Any] | None:
        """The tower the town's events routine last read, else a query on games that have it."""
        tower = getattr(channel, "tower", None)
        if tower is not None:
            return tower
        return await fetch_tower(channel, characters)

    async def _mangrove(self, channel: RFChannel) -> Mapping[str, Any] | None:
        """The banana island (v0.9.8.4a): None on older games or when the town doesn't answer."""
        return await channel.get_mangrove(max_age=MANGROVE_MAX_AGE_S)

    async def fetch(self, channel: RFChannel) -> dict[str, Any] | None:
        """The town's payload, or None while it restarts, is shut down or doesn't answer `players`."""
        if channel.is_restarting() or channel in getattr(self.manager.town_shutdown, "held", ()):
            return None
        town = channel.channel_name.lower()
        session = channel.channel_name
        known = self._characters.get(town)
        # With the last poll's players, the graphs needn't wait for this one's.
        early = asyncio.ensure_future(self.live_series(town, session, known)) if known else None
        try:
            players, multiplier, village = await asyncio.gather(
                channel.get_players(max_age=PLAYERS_MAX_AGE_S),
                self._multiplier(channel, town),
                self._village(channel, town),
            )
        except BaseException:
            if early is not None:
                __ = early.cancel()
            raise
        if players is None:
            if early is not None:
                __ = early.cancel()
            return None
        characters = [Character(x) for x in players]
        self._characters[town] = characters
        ids = {c.id for c in characters}

        async def live() -> GraphSeries:
            if early is not None and known is not None:
                graphs, answered = await early
                if not answered or ids == {c.id for c in known}:
                    return {k: s if k == TOWN else _only(s, ids) for k, s in graphs.items()}
                # Players came or went: the ones just fetched aren't asked for again.
                graphs, _ = await self.live_series(town, session, characters, reuse_s=SERIES_REUSE_S)
                return graphs
            graphs, _ = await self.live_series(town, session, characters)
            return graphs

        self._refresh_levels(town, session)
        graphs, tower, mangrove = await asyncio.gather(
            live(), self._tower(channel, characters), self._mangrove(channel))
        levels = self._levels.get(town)
        return playerlist.build_player_payload(
            channel.channel_name, characters, graphs["exp"],
            multiplier=multiplier, village=village, event_text=channel.event_text, tower=tower,
            mangrove=mangrove,
            dps_series=graphs["dps"], hps_series=graphs["hps"], state_series=graphs["state"],
            extra_series=_extra(graphs), levels_gained=levels[1] if levels else None,
            town_series=graphs.get(TOWN),
        )

    def _refresh_levels(self, town: str, session: str) -> None:
        """Reads the town's levels gained in the last day again, in the background,
        once the last read is `LEVELS_REFRESH_S` old (`LEVELS_RETRY_S` after a
        failed one). A poll never waits for it: it uses what the last read found."""
        now = self.clock()
        running = self._levels_tasks.get(town)
        if running is not None and not running.done():
            return
        if now < self._levels_due.get(town, now):
            return
        self._levels_due[town] = now + LEVELS_REFRESH_S

        async def read() -> None:
            gained = await playerseries.query_levels_gained(session)
            if gained is not None:
                self._levels[town] = (self.clock(), gained)
            else:
                self._levels_due[town] = self.clock() + LEVELS_RETRY_S

        self._levels_tasks[town] = asyncio.ensure_future(read())
