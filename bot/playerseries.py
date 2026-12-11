"""The players' graph series from Prometheus: EXP/second, DPS and HPS.

EXP comes from the recording rule `RECORDED_EXP` (one series per player) once
Prometheus has recorded it far enough back for the query, and otherwise from
`rf_player_stat_experience_total`, which has a series per skill per player and
costs about 17 times as much to read. `exp_recording_since()` checks how far
back the recording goes every `RECORDING_CHECK_S`.

`SeriesCache` keeps one town's series for one metric, range and step, and on
each refresh asks Prometheus only for the steps since the last one (plus a
little overlap), and for the whole range only for players it hasn't fetched.
Its points sit on a fixed grid (multiples of the step), so a refresh lines up
with what it already has.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Awaitable, Callable, Dict, Iterable, List, Sequence

from .prometheus import get_prometheus_series

logger = logging.getLogger(__name__)

Series = List[List[float]]  # [[unix time, value], ...], oldest first

DPS_METRIC = "rf_player_damage_per_second"
HPS_METRIC = "rf_player_healing_per_second"
# The recording rule in pc3-server's `rules/ravenfall.yml`, every 15 s:
#   sum by (session, player_id) (rate(rf_player_stat_experience_total{stat!="health"}[30s]))
RECORDED_EXP = "session_player:rf_player_stat_experience:rate30s"
RECORDING_CHECK_S = 600.0
# How far back the recording check looks: the longest graph range and some.
RECORDING_LOOKBACK_S = 25 * 3600
RECORDING_CHECK_STEP_S = 300

_recording_checked = -math.inf
_recording_since: float | None = None


def reset_recording_check() -> None:
    """Forgets the last recording check (for tests)."""
    global _recording_checked, _recording_since
    _recording_checked = -math.inf
    _recording_since = None


async def exp_recording_since(now: float | None = None) -> float | None:
    """When `RECORDED_EXP` starts, as far as `RECORDING_LOOKBACK_S` back, or None
    when Prometheus isn't recording it now. Checked at most every `RECORDING_CHECK_S`."""
    global _recording_checked, _recording_since
    now = time.time() if now is None else now
    if now - _recording_checked < RECORDING_CHECK_S:
        return _recording_since
    _recording_checked = now
    try:
        result = await get_prometheus_series(
            f"count({RECORDED_EXP})", RECORDING_LOOKBACK_S, RECORDING_CHECK_STEP_S, end=now)
    except Exception:
        logger.warning("Couldn't check the EXP recording rule", exc_info=True)
        return _recording_since
    values = result[0]["values"] if result else []
    if values and now - float(values[-1][0]) <= RECORDING_CHECK_STEP_S + 60:
        since = float(values[0][0])
    else:
        since = None
    if since != _recording_since:
        logger.info("EXP recording rule: %s", "absent" if since is None else f"recorded since {since:.0f}")
    _recording_since = since
    return since


def _id_matcher(ids: Sequence[str]) -> str:
    return "|".join(ids)


def exp_query(ids: Sequence[str], session: str, step_s: int, recorded: bool) -> str:
    """Each player's EXP/second; with a step over 20 s, averaged over the step
    (the recorded series has a point every 15 s)."""
    if recorded:
        selector = '%s{player_id=~"%s",session="%s"}' % (RECORDED_EXP, _id_matcher(ids), session)
        if step_s > 20:
            return "sum by (player_id) (avg_over_time(%s[%ds]))" % (selector, step_s)
        return "sum by (player_id) (%s)" % selector
    return (
        "sum by (player_id) (rate(rf_player_stat_experience_total"
        '{player_id=~"%s",session="%s",stat!="health"}[%ds]))'
        % (_id_matcher(ids), session, max(30, step_s))
    )


def combat_query(metric: str, ids: Sequence[str], session: str, step_s: int) -> str:
    """Each player's `metric` (DPS or HPS); with a step over 20 s, averaged over the step."""
    selector = '%s{player_id=~"%s",session="%s"}' % (metric, _id_matcher(ids), session)
    if step_s > 20:
        return "max by (player_id) (avg_over_time(%s[%ds]))" % (selector, step_s)
    return "max by (player_id) (%s)" % selector


def _by_player(result) -> Dict[str, Series]:
    return {s["metric"]["player_id"]: [[float(x), float(y)] for x, y in s["values"]] for s in result}


async def query_exp(ids: Sequence[str], session: str, start: float, end: float, step_s: int) -> Dict[str, Series] | None:
    """EXP/second by player id from `start` to `end`; None when Prometheus fails."""
    if not ids:
        return {}
    since = await exp_recording_since()
    recorded = since is not None and since <= start
    try:
        result = await get_prometheus_series(
            exp_query(ids, session, step_s, recorded), end - start, step_s, end=end)
    except Exception:
        logger.warning("Couldn't get the EXP series for %s", session, exc_info=True)
        return None
    return _by_player(result)


async def query_combat(
    metric: str, ids: Sequence[str], session: str, start: float, end: float, step_s: int,
) -> Dict[str, Series] | None:
    """`metric` by player id from `start` to `end`; None when Prometheus fails."""
    if not ids:
        return {}
    try:
        result = await get_prometheus_series(combat_query(metric, ids, session, step_s), end - start, step_s, end=end)
    except Exception:
        logger.warning("Couldn't get %s for %s", metric, session, exc_info=True)
        return None
    return _by_player(result)


Fetch = Callable[[Sequence[str], float, float], Awaitable[Dict[str, Series] | None]]


class SeriesCache:
    """One town's series for one metric over the last `duration_s`, refreshed incrementally.

    Args:
        fetch: `fetch(ids, start, end)`: the series of those players, or None on failure.
        duration_s: How far back the series go.
        step_s: Seconds between points; times are multiples of it.
        overlap: Steps fetched again on each refresh, for samples that came in late.
    """

    def __init__(self, fetch: Fetch, duration_s: int, step_s: int, overlap: int = 2):
        self._fetch = fetch
        self.duration_s = duration_s
        self.step_s = step_s
        self.overlap = overlap
        self._series: Dict[str, Series] = {}
        # Players whose whole range was fetched; they get only new steps after.
        self._covered: set[str] = set()
        self._end: float | None = None
        self.last_used = -math.inf
        self.full_fetches = 0
        self.partial_fetches = 0

    async def get(self, ids: Iterable[str], now: float | None = None) -> Dict[str, Series]:
        """The series of `ids` by id, the cached ones if Prometheus fails."""
        now = time.time() if now is None else now
        self.last_used = time.monotonic()
        ids = list(dict.fromkeys(ids))
        end = math.floor(now / self.step_s) * self.step_s
        start = end - self.duration_s
        if self._end is None or self._end < start:
            # Nothing yet, or too old to extend: start over.
            self._series.clear()
            self._covered.clear()
            self._end = None
        old = [i for i in ids if i in self._covered]
        new = [i for i in ids if i not in self._covered]
        since = start if self._end is None else max(start, self._end - self.overlap * self.step_s)

        async def none() -> Dict[str, Series] | None:
            return {}

        recent, whole = await asyncio.gather(
            self._fetch(old, since, end) if old else none(),
            self._fetch(new, start, end) if new else none(),
        )
        if old:
            self.partial_fetches += 1
        if new:
            self.full_fetches += 1
        keep = set(ids)
        series = {i: s for i, s in self._series.items() if i in keep}
        if recent is not None and old:
            for i in old:
                kept = [p for p in series.get(i, ()) if p[0] < since]
                added = recent.get(i, [])
                if kept or added:
                    series[i] = kept + added
                else:
                    series.pop(i, None)
            self._end = end
        if whole is not None and new:
            for i in new:
                if i in whole:
                    series[i] = whole[i]
            self._covered.update(new)
            if not old:
                self._end = end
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
        return dict(series)
