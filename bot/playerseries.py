"""The players' graph series from Prometheus: EXP/second, DPS, HPS, coins/hour,
kills/minute, rested time and total level, and the levels each player gained
in the last day.

EXP comes from the recording rule `RECORDED_EXP` (one series per player) once
Prometheus has recorded it far enough back for the query, and otherwise from
`rf_player_stat_experience_total`, which has a series per skill per player and
costs about 17 times as much to read. `exp_recording_since()` checks how far
back the recording goes every `RECORDING_CHECK_S`, one check at a time per event
loop: callers that come while it runs wait for it.

A query for a few players names them (`player_id=~"..."`); one for more than
`ID_REGEX_MAX` (a whole town) selects the town's session alone and keeps the
asked-for players from the result, since a regex of a few hundred ids makes a
URL of several KB that Prometheus must match against every series.

Each player's state (where they are and what they do, for the graphs'
event boundaries) comes from the recording rule `STATE_CODE` (see
`docs/prometheus/player-state-rules.yml` and `state_query`).

Short ranges (the live 10 minutes) time out after `SHORT_TIMEOUT_S`, longer
ones after `LONG_TIMEOUT_S`, so a slow Prometheus never holds up the player
feed for aiohttp's default of 5 minutes.

`SeriesCache` keeps one town's series for one metric, range and step, and on
each refresh asks Prometheus only for the steps since the last one (plus a
little overlap), and for the whole range only for players it hasn't fetched.
Its points sit on a fixed grid (multiples of the step), so a refresh lines up
with what it already has.

The exporter leaves out a town's series while the game doesn't answer its
query, which in a boss rush's loading freezes is 30 to 110 s every minute or
two, and every graph would have a hole there. `SeriesCache` fills a gap of up
to `BRIDGE_S` that has points on both sides (`bridge`): a straight line for
rates, the value before it for states, codes and counts (`HOLD`). It keeps
what Prometheus said and fills on the way out, so a gap still open at the
graph's end fills once its points after it come in.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Awaitable, Callable, Dict, Iterable, List, Sequence

from .prometheus import get_prometheus_instant, get_prometheus_series

logger = logging.getLogger(__name__)

Series = List[List[float]]  # [[unix time, value], ...], oldest first

DPS_METRIC = "rf_player_damage_per_second"
HPS_METRIC = "rf_player_healing_per_second"
# The recording rule in pc3-server's `rules/ravenfall.yml`, every 15 s:
#   sum by (session, player_id) (rate(rf_player_stat_experience_total{stat!="health"}[30s]))
RECORDED_EXP = "session_player:rf_player_stat_experience:rate30s"
# The player state recording rule (`docs/prometheus/player-state-rules.yml`), every 10 s:
# activity * 1024 + island * 32 + training, by session and player_id.
STATE_CODE = "session_player:rf_player_place:code"
RECORDING_CHECK_S = 600.0
# How far back the recording check looks: the longest graph range and some.
RECORDING_LOOKBACK_S = 25 * 3600
RECORDING_CHECK_STEP_S = 300
RECORDING_CHECK_TIMEOUT_S = 10.0
# After a failed check, the next one comes this long after it (not `RECORDING_CHECK_S`).
RECORDING_RETRY_S = 60.0
# More ids than this and a query selects the whole session instead of naming them.
ID_REGEX_MAX = 16
# Ranges up to `SHORT_RANGE_S` (the live graphs) get `SHORT_TIMEOUT_S`; longer ones `LONG_TIMEOUT_S`.
SHORT_RANGE_S = 1200
SHORT_TIMEOUT_S = 8.0
LONG_TIMEOUT_S = 20.0

_recording_checked = -math.inf
_recording_since: float | None = None
# The check running on each event loop, which later callers on that loop wait for.
_recording_checks: dict[asyncio.AbstractEventLoop, asyncio.Task[float | None]] = {}


def reset_recording_check() -> None:
    """Forgets the last recording check (for tests)."""
    global _recording_checked, _recording_since
    _recording_checked = -math.inf
    _recording_since = None
    _recording_checks.clear()


async def exp_recording_since(now: float | None = None) -> float | None:
    """When `RECORDED_EXP` starts, as far as `RECORDING_LOOKBACK_S` back, or None
    when Prometheus isn't recording it now.

    Checked at most every `RECORDING_CHECK_S`. While a check runs, other callers
    on the same loop wait for it rather than send their own or answer with what
    was known before it.
    """
    now = time.time() if now is None else now
    if now - _recording_checked < RECORDING_CHECK_S:
        return _recording_since
    loop = asyncio.get_running_loop()
    task = _recording_checks.get(loop)
    if task is None or task.done():
        for other in [x for x in _recording_checks if x.is_closed()]:
            del _recording_checks[other]
        task = loop.create_task(_check_recording(now), name="exp-recording-check")
        _recording_checks[loop] = task

        def forget(done: asyncio.Task[float | None], loop: asyncio.AbstractEventLoop = loop) -> None:
            if _recording_checks.get(loop) is done:
                del _recording_checks[loop]

        task.add_done_callback(forget)
    # A caller that gives up (its own timeout) leaves the check running for the others.
    return await asyncio.shield(task)


async def _check_recording(now: float) -> float | None:
    """Asks Prometheus how far back `RECORDED_EXP` goes and remembers it."""
    global _recording_checked, _recording_since
    try:
        result = await get_prometheus_series(
            f"count({RECORDED_EXP})", RECORDING_LOOKBACK_S, RECORDING_CHECK_STEP_S, end=now,
            timeout=RECORDING_CHECK_TIMEOUT_S)
    except Exception:
        logger.warning("Couldn't check the EXP recording rule", exc_info=True)
        _recording_checked = now - RECORDING_CHECK_S + RECORDING_RETRY_S
        return _recording_since
    values = result[0]["values"] if result else []
    if values and now - float(values[-1][0]) <= RECORDING_CHECK_STEP_S + 60:
        since = float(values[0][0])
    else:
        since = None
    if since != _recording_since:
        logger.info("EXP recording rule: %s", "absent" if since is None else f"recorded since {since:.0f}")
    _recording_since = since
    _recording_checked = now
    return since


def names_ids(ids: Sequence[str]) -> bool:
    """Whether a query for `ids` names them, rather than select their whole session."""
    return len(ids) <= ID_REGEX_MAX


def _labels(ids: Sequence[str], session: str, *extra: str) -> str:
    """The label matchers for `ids` in `session`: the ids by name only when there are few."""
    labels = ['player_id=~"%s"' % "|".join(ids)] if names_ids(ids) else []
    labels.append('session="%s"' % session)
    labels.extend(extra)
    return ",".join(labels)


def exp_query(ids: Sequence[str], session: str, step_s: int, recorded: bool) -> str:
    """Each player's EXP/second; with a step over 20 s, averaged over the step
    (the recorded series has a point every 15 s).

    With more than `ID_REGEX_MAX` ids it is the whole session's: filter the result.
    """
    if recorded:
        selector = "%s{%s}" % (RECORDED_EXP, _labels(ids, session))
        if step_s > 20:
            return "sum by (player_id) (avg_over_time(%s[%ds]))" % (selector, step_s)
        return "sum by (player_id) (%s)" % selector
    return (
        "sum by (player_id) (rate(rf_player_stat_experience_total{%s}[%ds]))"
        % (_labels(ids, session, 'stat!="health"'), max(30, step_s))
    )


def combat_query(metric: str, ids: Sequence[str], session: str, step_s: int) -> str:
    """Each player's `metric` (DPS or HPS); with a step over 20 s, averaged over the step.

    With more than `ID_REGEX_MAX` ids it is the whole session's: filter the result.
    """
    selector = "%s{%s}" % (metric, _labels(ids, session))
    if step_s > 20:
        return "max by (player_id) (avg_over_time(%s[%ds]))" % (selector, step_s)
    return "max by (player_id) (%s)" % selector


def state_query(ids: Sequence[str], session: str, step_s: int) -> str:
    """Each player's state code (`STATE_CODE`), the highest in each step: the
    codes are ordered so that the highest is the activity most worth seeing
    (a gate over sailing), so a short one isn't lost in a long step.

    With more than `ID_REGEX_MAX` ids it is the whole session's: filter the result.
    """
    selector = "%s{%s}" % (STATE_CODE, _labels(ids, session))
    return "max by (player_id) (max_over_time(%s[%ds]))" % (selector, max(10, step_s))


# The graphs `player_query` makes, by kind: coins/hour, kills/minute, rested
# seconds, and total level (every skill's base level summed, so it steps up on
# each level up).
COINS = "coins"
KILLS = "kills"
REST = "rest"
LEVEL = "level"
PLAYER_KINDS = (COINS, KILLS, REST, LEVEL)
COINS_METRIC = "rf_player_coins_total"
KILLS_METRIC = "rf_player_kills_total"
REST_METRIC = "rf_player_rested_time_seconds"
LEVEL_METRIC = "rf_player_stat_base_level"


def player_query(kind: str, ids: Sequence[str], session: str, step_s: int) -> str:
    """Each player's `kind` (`PLAYER_KINDS`) graph.

    Coins and kills are what was gained over each window (at least a minute,
    else the step) as a rate: the value now less the value a window ago, never
    below 0, since coins (a gauge) go down when spent and kills restart with
    the session. Overlapping windows count a gain in several points, each
    scaled to the window, so the points' average is still the rate.

    With more than `ID_REGEX_MAX` ids it is the whole session's: filter the result.
    """
    window = max(60, step_s)
    if kind in (COINS, KILLS):
        metric, per = (COINS_METRIC, 3600) if kind == COINS else (KILLS_METRIC, 60)
        selector = "%s{%s}" % (metric, _labels(ids, session))
        return "max by (player_id) (clamp_min(%s - %s offset %ds, 0)) * %s" % (
            selector, selector, window, repr(per / window))
    if kind == REST:
        selector = "%s{%s}" % (REST_METRIC, _labels(ids, session))
        if step_s > 20:
            return "max by (player_id) (avg_over_time(%s[%ds]))" % (selector, step_s)
        return "max by (player_id) (%s)" % selector
    if kind == LEVEL:
        selector = "%s{%s}" % (LEVEL_METRIC, _labels(ids, session))
        return "sum by (player_id) (max_over_time(%s[%ds]))" % (selector, max(30, step_s))
    raise ValueError(f"no such graph: {kind}")


async def query_player(
    kind: str, ids: Sequence[str], session: str, start: float, end: float, step_s: int,
    *, timeout: float | None = None,
) -> Dict[str, Series] | None:
    """`kind` (`PLAYER_KINDS`) by player id from `start` to `end`; None when Prometheus fails.

    Args:
        kind: `COINS`, `KILLS`, `REST` or `LEVEL`.
        ids: The players' ids.
        session: The town's session (its channel name).
        start: The range's start (unix time).
        end: The range's end (unix time).
        step_s: Seconds between points.
        timeout: Seconds the query may take; `query_timeout()` by default.
    """
    if not ids:
        return {}
    try:
        result = await get_prometheus_series(
            player_query(kind, ids, session, step_s), end - start, step_s, end=end,
            timeout=query_timeout(start, end) if timeout is None else timeout)
    except Exception:
        logger.warning("Couldn't get the %s graphs for %s", kind, session, exc_info=True)
        return None
    return _by_player(result, ids)


# The levels each player gained over the last day: each skill's base level now
# less its lowest in the day (read every 5 minutes, which is plenty for levels
# and much cheaper than every sample).
LEVELS_GAINED_QUERY = (
    'sum by (player_id, stat) (%(m)s{session="%(s)s"} - min_over_time(%(m)s{session="%(s)s"}[24h:5m])) > 0'
)
LEVELS_GAINED_TIMEOUT_S = 15.0


async def query_levels_gained(session: str) -> Dict[str, Dict[str, int]] | None:
    """Each player's levels gained in the last 24 hours, by player id, then by
    skill (the `stat` label, like `mining`); players who gained none are left
    out. None when Prometheus fails."""
    try:
        result = await get_prometheus_instant(
            LEVELS_GAINED_QUERY % {"m": LEVEL_METRIC, "s": session}, timeout=LEVELS_GAINED_TIMEOUT_S)
    except Exception:
        logger.warning("Couldn't get the levels gained in %s", session, exc_info=True)
        return None
    out: Dict[str, Dict[str, int]] = {}
    for s in result or ():
        labels = s.get("metric", {})
        player, stat = labels.get("player_id"), labels.get("stat")
        try:
            gained = int(round(float(s["value"][1])))
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if player and stat and gained > 0:
            out.setdefault(player, {})[stat] = gained
    return out


# The town's own graphs (`town_query`), by kind. Each kind's series have names
# of their own: the town's `players` and `exp`, `events` (`TOWN_EVENTS` codes),
# `mult` (the global multiplier, whose changes the page marks on the EXP
# graphs), `place:<island>` (and `place:Sailing`) and `skill:<stat>`.
TOWN_PLAYERS = "players"
TOWN_EXP = "exp"
TOWN_EVENTS_KIND = "events"
TOWN_PLACES = "places"
TOWN_SKILLS = "skills"
TOWN_MULT = "mult"
TOWN_KINDS = (TOWN_PLAYERS, TOWN_EXP, TOWN_EVENTS_KIND, TOWN_MULT, TOWN_PLACES, TOWN_SKILLS)
# The islands `rf_island_players_total` counts, in the game's order. The page
# stacks them in this order, then Sailing, then Elsewhere (the players on none:
# in a dungeon or the tower, which the page works out).
TOWN_ISLANDS = ("Home", "Away", "Ironhill", "Kyo", "Heim", "Atria", "Eldara", "Mangrove", "Ravebridge", "War",
                "Tower")
SAILING = "Sailing"
# The skills `rf_session_experience_by_skill_total` counts (its `stat` label).
TOWN_SKILLS_STATS = ("attack", "defense", "strength", "health", "magic", "ranged", "healing", "woodcutting",
                     "fishing", "mining", "crafting", "cooking", "farming", "slayer", "sailing", "gathering",
                     "alchemy", "taming")
# The town's event codes, from least to most worth seeing (the highest in a step
# wins). `web/static/players.js` has the same list (TOWN_EVENTS): change both.
# "towerboss" is a tower boss countdown or fight, not players on the floors,
# which some towns have all day; "pirates" a pirate raid on the banana island (v0.9.8.4a).
TOWN_EVENTS = ("", "ravebridge", "pirates", "towerboss", "raid", "break", "dungeon", "gate")
# Each event flag's series, from the town's metrics (`town_query`).
TOWN_EVENT_FLAGS = {
    "ravebridge": "rf_ravebridge_active",
    "pirates": "rf_mangrove_pirates_running",
    "towerboss": 'rf_tower_info{phase=~"Countdown|Fight"}',
    "raid": "rf_raid_started",
    "break": "rf_raid_is_break",
    "dungeon": "rf_dungeon_started",
    "gate": "rf_dungeon_is_gate",
}


def town_series_ids(kind: str) -> List[str]:
    """The names of a town kind's series."""
    if kind == TOWN_PLACES:
        return [f"place:{i}" for i in (*TOWN_ISLANDS, SAILING)]
    if kind == TOWN_SKILLS:
        return [f"skill:{s}" for s in TOWN_SKILLS_STATS]
    return [kind]


def _town(metric: str, session: str) -> str:
    """`metric` (which may have matchers of its own, `name{a="b"}`) for the town's session."""
    if metric.endswith("}"):
        return '%s,session="%s"}' % (metric[:-1], session)
    return '%s{session="%s"}' % (metric, session)


def town_query(kind: str, session: str, step_s: int) -> str:
    """A town kind's query (see `TOWN_KINDS`). Its series carry `name` (the
    series name without the kind's prefix: an island, a skill, an event flag),
    except the town's players, EXP and multiplier, which are one series each."""
    window = max(60, step_s)
    if kind == TOWN_PLAYERS:
        selector = _town("rf_players_in_session", session)
        if step_s > 20:
            return "max(avg_over_time(%s[%ds]))" % (selector, step_s)
        return "max(%s)" % selector
    if kind == TOWN_EXP:
        return "sum(rate(%s[%ds])) * 3600" % (_town("rf_session_experience_total", session), window)
    if kind == TOWN_MULT:
        # The last value in each step, so a change lands in the step it happened in.
        return "max(last_over_time(%s[%ds]))" % (_town("rf_multiplier_value", session), max(20, step_s))
    if kind == TOWN_SKILLS:
        return ('label_replace(sum by (stat) (rate(%s[%ds])) * 3600, "name", "$1", "stat", "(.*)")'
                % (_town("rf_session_experience_by_skill_total", session), window))

    def over(metric: str) -> str:
        selector = _town(metric, session)
        return "avg_over_time(%s[%ds])" % (selector, step_s) if step_s > 20 else selector

    if kind == TOWN_PLACES:
        return ('label_replace(max by (island) (%s), "name", "$1", "island", "(.*)")'
                ' or label_replace(max(%s), "name", "%s", "", "")'
                % (over("rf_island_players_total"), over("rf_ferry_players_total"), SAILING))
    if kind == TOWN_EVENTS_KIND:
        # Each flag's highest in the step, so a short raid isn't lost; `town_events` makes the codes.
        w = max(20, step_s)
        return " or ".join(
            'label_replace(max(max_over_time(%s[%ds])), "name", "%s", "", "")' % (_town(m, session), w, flag)
            for flag, m in TOWN_EVENT_FLAGS.items())
    raise ValueError(f"no such town graph: {kind}")


def town_events(flags: Dict[str, Series]) -> Series:
    """The town's event codes (`TOWN_EVENTS` indexes) from each flag's series:
    at each time, the most worth seeing of the events going on. The game runs a
    break as a raid and a gate as a dungeon, so their flags count only with that event."""
    values: Dict[float, Dict[str, float]] = {}
    for flag, series in flags.items():
        for t, v in series:
            values.setdefault(t, {})[flag] = v
    out: Series = []
    for t in sorted(values):
        on = {f for f, v in values[t].items() if v > 0}
        # A break is a raid and a gate a dungeon: their flags alone mean nothing.
        if "raid" not in on:
            on.discard("break")
        if "dungeon" not in on:
            on.discard("gate")
        code = max((TOWN_EVENTS.index(f) for f in on if f in TOWN_EVENTS), default=0)
        out.append([t, float(code)])
    return out


async def query_town(
    kind: str, session: str, start: float, end: float, step_s: int, *, timeout: float | None = None,
) -> Dict[str, Series] | None:
    """A town kind's series by name (`town_series_ids`) from `start` to `end`;
    None when Prometheus fails.

    Args:
        kind: One of `TOWN_KINDS`.
        session: The town's session (its channel name).
        start: The range's start (unix time).
        end: The range's end (unix time).
        step_s: Seconds between points.
        timeout: Seconds the query may take; `query_timeout()` by default.
    """
    try:
        result = await get_prometheus_series(
            town_query(kind, session, step_s), end - start, step_s, end=end,
            timeout=query_timeout(start, end) if timeout is None else timeout)
    except Exception:
        logger.warning("Couldn't get the town's %s graph for %s", kind, session, exc_info=True)
        return None
    found = {
        s.get("metric", {}).get("name", kind): [[float(x), float(y)] for x, y in s["values"]]
        for s in result
    }
    if kind in (TOWN_PLAYERS, TOWN_EXP, TOWN_MULT):
        return {kind: found[kind]} if kind in found else {}
    if kind == TOWN_EVENTS_KIND:
        return {kind: town_events(found)} if found else {}
    prefix = "place:" if kind == TOWN_PLACES else "skill:"
    wanted = set(town_series_ids(kind))
    return {prefix + name: s for name, s in found.items() if prefix + name in wanted}


def query_timeout(start: float, end: float) -> float:
    """How long a range query from `start` to `end` may take: `SHORT_TIMEOUT_S` or `LONG_TIMEOUT_S`."""
    return SHORT_TIMEOUT_S if end - start <= SHORT_RANGE_S else LONG_TIMEOUT_S


def _by_player(result, ids: Sequence[str]) -> Dict[str, Series]:
    """The series of `ids` in `result`, by player id."""
    wanted = set(ids)
    return {
        s["metric"]["player_id"]: [[float(x), float(y)] for x, y in s["values"]]
        for s in result
        if s.get("metric", {}).get("player_id") in wanted
    }


async def query_exp(
    ids: Sequence[str], session: str, start: float, end: float, step_s: int, *, timeout: float | None = None,
) -> Dict[str, Series] | None:
    """EXP/second by player id from `start` to `end`; None when Prometheus fails.

    Args:
        ids: The players' ids.
        session: The town's session (its channel name).
        start: The range's start (unix time).
        end: The range's end (unix time).
        step_s: Seconds between points.
        timeout: Seconds the query may take; `query_timeout()` by default.
    """
    if not ids:
        return {}
    since = await exp_recording_since()
    recorded = since is not None and since <= start
    try:
        result = await get_prometheus_series(
            exp_query(ids, session, step_s, recorded), end - start, step_s, end=end,
            timeout=query_timeout(start, end) if timeout is None else timeout)
    except Exception:
        logger.warning("Couldn't get the EXP series for %s", session, exc_info=True)
        return None
    return _by_player(result, ids)


async def query_combat(
    metric: str, ids: Sequence[str], session: str, start: float, end: float, step_s: int,
    *, timeout: float | None = None,
) -> Dict[str, Series] | None:
    """`metric` by player id from `start` to `end`; None when Prometheus fails.

    Args:
        metric: `DPS_METRIC` or `HPS_METRIC`.
        ids: The players' ids.
        session: The town's session (its channel name).
        start: The range's start (unix time).
        end: The range's end (unix time).
        step_s: Seconds between points.
        timeout: Seconds the query may take; `query_timeout()` by default.
    """
    if not ids:
        return {}
    try:
        result = await get_prometheus_series(
            combat_query(metric, ids, session, step_s), end - start, step_s, end=end,
            timeout=query_timeout(start, end) if timeout is None else timeout)
    except Exception:
        logger.warning("Couldn't get %s for %s", metric, session, exc_info=True)
        return None
    return _by_player(result, ids)


async def query_state(
    ids: Sequence[str], session: str, start: float, end: float, step_s: int, *, timeout: float | None = None,
) -> Dict[str, Series] | None:
    """State codes (`STATE_CODE`) by player id from `start` to `end`; None when
    Prometheus fails, {} for players before the rule recorded them.

    Args:
        ids: The players' ids.
        session: The town's session (its channel name).
        start: The range's start (unix time).
        end: The range's end (unix time).
        step_s: Seconds between points.
        timeout: Seconds the query may take; `query_timeout()` by default.
    """
    if not ids:
        return {}
    try:
        result = await get_prometheus_series(
            state_query(ids, session, step_s), end - start, step_s, end=end,
            timeout=query_timeout(start, end) if timeout is None else timeout)
    except Exception:
        logger.warning("Couldn't get the player states for %s", session, exc_info=True)
        return None
    return _by_player(result, ids)


Fetch = Callable[[Sequence[str], float, float], Awaitable[Dict[str, Series] | None]]

# The longest gap `bridge` fills: seconds between the points on either side.
# A game's loading freeze leaves out up to 110 s; a restart is longer.
BRIDGE_S = 120
# How `bridge` fills a gap: a straight line between its ends, or the value before it.
LINEAR = "linear"
HOLD = "hold"


def bridge(series: Series, step_s: int, how: str = LINEAR, max_gap_s: float = BRIDGE_S) -> Series:
    """`series` with its gaps of up to `max_gap_s` (from the point before to the
    point after) filled with a point each `step_s`: on the line between the two
    (`LINEAR`), or at the value before (`HOLD`, for codes, levels and counts).

    A gap at either end stays: nothing says the series goes on.
    """
    out: Series = []
    for p in series:
        if out:
            t0, v0 = out[-1]
            t1, v1 = p
            gap = t1 - t0
            if step_s < gap <= max_gap_s:
                t = t0 + step_s
                while t < t1 - step_s / 2:
                    out.append([t, v0 if how == HOLD else v0 + (v1 - v0) * (t - t0) / gap])
                    t += step_s
        out.append(p)
    return out


class SeriesCache:
    """One town's series for one metric over the last `duration_s`, refreshed incrementally.

    Args:
        fetch: `fetch(ids, start, end)`: the series of those players, or None on failure.
        duration_s: How far back the series go.
        step_s: Seconds between points; times are multiples of it.
        overlap: Steps fetched again on each refresh, for samples that came in late.
        clock: Monotonic seconds, for `last_used` and `get`'s `reuse_s`.
        fill: How `get` and `cached` fill short gaps (`LINEAR`, `HOLD`, see
            `bridge`), or None to leave them.
    """

    def __init__(
        self, fetch: Fetch, duration_s: int, step_s: int, overlap: int = 2,
        clock: Callable[[], float] = time.monotonic, fill: str | None = None,
    ):
        self._fetch = fetch
        self.duration_s = duration_s
        self.step_s = step_s
        self.overlap = overlap
        self.clock = clock
        self.fill = fill
        self._series: Dict[str, Series] = {}
        # Players whose whole range was fetched; they get only new steps after.
        self._covered: set[str] = set()
        self._end: float | None = None
        # When (clock) the covered players were last fetched up to `_end`.
        self._refreshed_at = -math.inf
        self.last_used = -math.inf
        self.full_fetches = 0
        self.partial_fetches = 0

    def cached(self, ids: Iterable[str]) -> Dict[str, Series]:
        """The cached series of `ids` by id, without asking Prometheus (as of the last `get`)."""
        return {i: self._filled(self._series[i]) for i in dict.fromkeys(ids) if i in self._series}

    def _filled(self, series: Series) -> Series:
        """`series` with its short gaps filled (`fill`); the cache keeps it as fetched."""
        return series if self.fill is None else bridge(series, self.step_s, self.fill)

    async def get(self, ids: Iterable[str], now: float | None = None, *, reuse_s: float = 0.0) -> Dict[str, Series]:
        """The series of `ids` by id, the cached ones if Prometheus fails.

        Args:
            ids: The players' ids.
            now: The unix time the range ends at (rounded down to a step).
            reuse_s: Players already fetched up to this step within the last
                `reuse_s` seconds aren't fetched again; only new players are.
        """
        now = time.time() if now is None else now
        self.last_used = self.clock()
        ids = list(dict.fromkeys(ids))
        end = math.floor(now / self.step_s) * self.step_s
        # Whole steps back, so a whole fetch's points sit on the grid a refresh's do
        # (a graph with both, off by part of a step, packs badly on the site).
        start = end - math.ceil(self.duration_s / self.step_s) * self.step_s
        if self._end is None or self._end < start:
            # Nothing yet, or too old to extend: start over.
            self._series.clear()
            self._covered.clear()
            self._end = None
        old = [i for i in ids if i in self._covered]
        new = [i for i in ids if i not in self._covered]
        if old and reuse_s > 0 and self._end == end and self.clock() - self._refreshed_at < reuse_s:
            refresh: list[str] = []
        else:
            refresh = old
        since = start if self._end is None else max(start, self._end - self.overlap * self.step_s)

        async def none() -> Dict[str, Series] | None:
            return {}

        recent, whole = await asyncio.gather(
            self._fetch(refresh, since, end) if refresh else none(),
            self._fetch(new, start, end) if new else none(),
        )
        if refresh:
            self.partial_fetches += 1
        if new:
            self.full_fetches += 1
        keep = set(ids)
        series = {i: s for i, s in self._series.items() if i in keep}
        if recent is not None and refresh:
            for i in refresh:
                kept = [p for p in series.get(i, ()) if p[0] < since]
                added = recent.get(i, [])
                if kept or added:
                    series[i] = kept + added
                else:
                    series.pop(i, None)
            self._end = end
            self._refreshed_at = self.clock()
        if whole is not None and new:
            for i in new:
                if i in whole:
                    series[i] = whole[i]
            self._covered.update(new)
            if not old:
                self._end = end
                self._refreshed_at = self.clock()
        self._covered &= keep
        cutoff = start - self.step_s
        for i, s in list(series.items()):
            if s and s[0][0] < cutoff:
                s = [p for p in s if p[0] >= cutoff]
                if s:
                    series[i] = s
                else:
                    del series[i]
        self._series = series
        return {i: self._filled(s) for i, s in series.items()}
