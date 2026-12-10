"""Each town's players for the site's live page (`/p/<town>`), every 15 s while
someone watches it.

The site tells the bot which towns its viewers have open (`sitepush.demand`).
For each, `PlayerFeed` runs the same queries as `!playerlist` (players,
multiplier, village, tower, and the EXP series from Prometheus), builds
`playerlist.build_player_payload`, and publishes it on the `players` topic. A
town is polled at most once per `interval`, however many people watch it, and
stops being polled `grace` seconds after its last viewer leaves. The queries go
through `TownQuery` like every other, so a `players` answer another caller just
fetched is used again.

Viewers who pick a longer graph range demand `<town>@<seconds>` on
`players.history`; each demanded range is fetched from Prometheus (no game
queries) every `playerlist.history_refresh(range)` and published there.

While a town restarts, is shut down or doesn't answer, its last payload is
published again with `status` `offline` and a `reason`, so the page keeps the
last table and says why it's old.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, Mapping

from . import playerlist, sitepush
from .prometheus import get_prometheus_series
from .ravenfall import Character

if TYPE_CHECKING:
    from .ravenfallchannel import RFChannel
    from .ravenfallmanager import RFChannelManager

logger = logging.getLogger(__name__)

TOPIC = "players"
TOWNS_TOPIC = "players.towns"
# A town's longer graphs, key `<town>@<seconds>` (`playerlist.build_history_payload`).
HISTORY_TOPIC = "players.history"
INTERVAL_S = 15.0
GRACE_S = 30.0
TICK_S = 1.0
POLL_TIMEOUT_S = 30.0
# After a slow poll, the next one still waits this long.
MIN_GAP_S = 5.0
EXP_SERIES_S = 10 * 60
DPS_METRIC = "rf_player_damage_per_second"
HPS_METRIC = "rf_player_healing_per_second"


async def fetch_exp_series(
    characters: Iterable[Character], session: str, duration_s: int = EXP_SERIES_S, step_s: int = 20,
) -> Dict[str, playerlist.ExpSeries]:
    """Each character's EXP/second over the last `duration_s` (10 minutes), by character id.

    With a step over 30 s, each point is the average over its step. {} when Prometheus fails.
    """
    ids = [c.id for c in characters]
    if not ids:
        return {}
    query = (
        "sum by (player_id) (rate(rf_player_stat_experience_total"
        "{player_id=~\"%s\",session=\"%s\",stat!=\"health\"}[%ds]))"
        % ("|".join(ids), session, max(30, step_s))
    )
    try:
        result = await get_prometheus_series(query, duration_s, step_s)
    except Exception:
        logger.warning("Couldn't get the EXP series for %s", session, exc_info=True)
        return {}
    return {
        s['metric']['player_id']: [[x, float(y)] for x, y in s['values']]
        for s in result
    }


async def fetch_combat_series(
    metric: str, characters: Iterable[Character], session: str, duration_s: int = EXP_SERIES_S, step_s: int = 20,
) -> Dict[str, playerlist.ExpSeries]:
    """Each character's `metric` over the last `duration_s` (10 minutes), by character id.

    `metric` is the exporter's `rf_player_damage_per_second` (DPS) or
    `rf_player_healing_per_second` (HPS), from v0.9.8.3a games. With a step over
    20 s, each point is the average over its step. {} when Prometheus fails or
    has none.
    """
    ids = [c.id for c in characters]
    if not ids:
        return {}
    selector = "%s{player_id=~\"%s\",session=\"%s\"}" % (metric, "|".join(ids), session)
    if step_s > 20:
        query = "max by (player_id) (avg_over_time(%s[%ds]))" % (selector, step_s)
    else:
        query = "max by (player_id) (%s)" % selector
    try:
        result = await get_prometheus_series(query, duration_s, step_s)
    except Exception:
        logger.warning("Couldn't get %s for %s", metric, session, exc_info=True)
        return {}
    return {
        s['metric']['player_id']: [[x, float(y)] for x, y in s['values']]
        for s in result
    }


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
        interval: float = INTERVAL_S,
        grace: float = GRACE_S,
        tick: float = TICK_S,
        poll_timeout: float = POLL_TIMEOUT_S,
        min_gap: float = MIN_GAP_S,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.manager = manager
        self._publish = publish or sitepush.publish
        self._demand = demand or (lambda: sitepush.demand(TOPIC))
        self._enabled = enabled or sitepush.enabled
        self._fetch = fetch or self.fetch
        self._history_demand = history_demand or (lambda: sitepush.demand(HISTORY_TOPIC))
        self._fetch_history = fetch_history or self.fetch_history
        self.interval = interval
        self.grace = grace
        self.tick_s = tick
        self.poll_timeout = poll_timeout
        self.min_gap = min_gap
        self.clock = clock
        self._last_demanded: dict[str, float] = {}
        self._next_due: dict[str, float] = {}
        self._polls: dict[str, asyncio.Task[None]] = {}
        self._last_good: dict[str, dict[str, Any]] = {}
        self._towns_published = False
        self._task: asyncio.Task[None] | None = None
        self.polls = 0
        # The characters of each town's last poll, for its history.
        self._characters: dict[str, list[Character]] = {}
        self._hist_last_demanded: dict[str, float] = {}
        self._hist_next_due: dict[str, float] = {}
        self._hist_polls: dict[str, asyncio.Task[None]] = {}
        self.history_polls = 0

    def towns(self) -> dict[str, RFChannel]:
        return {c.channel_name.lower(): c for c in self.manager.channels}

    def watched(self) -> list[str]:
        """The towns being polled now (watched, or within the grace period)."""
        return sorted(self._last_demanded)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="player-feed")

    async def stop(self) -> None:
        tasks = [t for t in (self._task, *self._polls.values(), *self._hist_polls.values()) if t is not None]
        self._task = None
        self._polls.clear()
        self._hist_polls.clear()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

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
            self._towns_published = self._publish(TOWNS_TOPIC, "all", sorted(towns))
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

    async def _poll(self, key: str, channel: RFChannel) -> None:
        start = self.clock()
        self.polls += 1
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
            # Nothing yet (the town's first poll hasn't come back): try again soon.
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
        has_combat = any(c.has_tower_columns for c in characters)
        exp_series, dps_series, hps_series = await asyncio.gather(
            fetch_exp_series(characters, channel.channel_name, range_s, step),
            fetch_combat_series(DPS_METRIC, characters, channel.channel_name, range_s, step)
            if has_combat else _no_series(),
            fetch_combat_series(HPS_METRIC, characters, channel.channel_name, range_s, step)
            if has_combat else _no_series(),
        )
        return playerlist.build_history_payload(
            characters, exp_series, dps_series, hps_series, range_s=range_s, step=step)

    def offline_payload(self, key: str, channel: RFChannel) -> dict[str, Any]:
        """The last table (if any) marked offline, with why."""
        if channel.is_restarting():
            reason = "The town is restarting."
        elif channel in getattr(self.manager.town_shutdown, "held", ()):
            reason = "The town is shut down."
        else:
            reason = "The town isn't answering."
        last = self._last_good.get(key)
        if last is not None:
            return {**last, "status": "offline", "reason": reason}
        return {
            "v": playerlist.PAYLOAD_VERSION, "status": "offline", "reason": reason, "town": channel.channel_name,
            "at": None, "header": {}, "count": 0, "columns": [], "rows": [],
        }

    async def fetch(self, channel: RFChannel) -> dict[str, Any] | None:
        """The town's payload, or None while it restarts, is shut down or doesn't answer."""
        if channel.is_restarting() or channel in getattr(self.manager.town_shutdown, "held", ()):
            return None
        players, multiplier, village = await asyncio.gather(
            channel.get_players(),
            channel.get_one_row("multiplier"),
            channel.get_one_row("village"),
        )
        if any(x is None for x in (players, multiplier, village)):
            return None
        characters = [Character(x) for x in players]
        self._characters[channel.channel_name.lower()] = characters
        has_combat = any(c.has_tower_columns for c in characters)
        exp_series, dps_series, hps_series, tower = await asyncio.gather(
            fetch_exp_series(characters, channel.channel_name),
            fetch_combat_series(DPS_METRIC, characters, channel.channel_name) if has_combat else _no_series(),
            fetch_combat_series(HPS_METRIC, characters, channel.channel_name) if has_combat else _no_series(),
            fetch_tower(channel, characters),
        )
        return playerlist.build_player_payload(
            channel.channel_name, characters, exp_series,
            multiplier=multiplier, village=village, event_text=channel.event_text, tower=tower,
            dps_series=dps_series, hps_series=hps_series,
        )
