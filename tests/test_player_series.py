"""The player graph series: incremental caches and the EXP recording rule (`bot/playerseries.py`)."""

from __future__ import annotations

import math
import unittest.mock

from async_case import AsyncTestCase

from bot import playerseries
from bot.playerseries import SeriesCache

STEP = 20
T0 = 1_800_000_000  # A multiple of STEP


def value(i: str, t: float) -> float:
    return float(int(i) * 1000 + t % 997)


class FakeFetch:
    def __init__(self):
        self.calls: list[tuple[tuple[str, ...], float, float]] = []
        self.fail = False
        self.missing: set[str] = set()

    async def __call__(self, ids, start, end):
        self.calls.append((tuple(ids), start, end))
        if self.fail:
            return None
        n = int((end - start) // STEP)
        return {
            i: [[start + k * STEP, value(i, start + k * STEP)] for k in range(n + 1)]
            for i in ids if i not in self.missing
        }


def full(ids, end, duration=600):
    start = end - duration
    return {i: [[t, value(i, t)] for t in range(start, end + 1, STEP)] for i in ids}


class Cache(AsyncTestCase):
    async def test_first_fetch_is_whole_then_only_new_steps(self):
        fetch = FakeFetch()
        cache = SeriesCache(fetch, 600, STEP)
        got = await cache.get(["1", "2"], now=T0 + 7)
        self.assertEqual(fetch.calls, [(("1", "2"), T0 - 600, T0)])
        self.assertEqual(got, full(["1", "2"], T0))

        got = await cache.get(["1", "2"], now=T0 + 47)
        end = T0 + 40
        self.assertEqual(fetch.calls[-1], (("1", "2"), T0 - 2 * STEP, end), "two steps of overlap")
        self.assertEqual({i: s[-31:] for i, s in got.items()}, full(["1", "2"], end))
        self.assertLessEqual(got["1"][0][0], end - 600)
        self.assertEqual((cache.full_fetches, cache.partial_fetches), (1, 1))

    async def test_a_new_player_gets_the_whole_range_alone(self):
        fetch = FakeFetch()
        cache = SeriesCache(fetch, 600, STEP)
        await cache.get(["1"], now=T0)
        got = await cache.get(["1", "3"], now=T0 + 20)
        self.assertIn((("1",), T0 - 40, T0 + 20), fetch.calls)
        self.assertIn((("3",), T0 + 20 - 600, T0 + 20), fetch.calls)
        self.assertEqual(got["3"], full(["3"], T0 + 20)["3"])

    async def test_leavers_are_dropped_and_returners_fetched_whole(self):
        fetch = FakeFetch()
        cache = SeriesCache(fetch, 600, STEP)
        await cache.get(["1", "2"], now=T0)
        got = await cache.get(["1"], now=T0 + 20)
        self.assertEqual(set(got), {"1"})
        await cache.get(["1", "2"], now=T0 + 40)
        self.assertIn((("2",), T0 + 40 - 600, T0 + 40), fetch.calls)

    async def test_failure_keeps_the_cache_and_catches_up_after(self):
        fetch = FakeFetch()
        cache = SeriesCache(fetch, 600, STEP)
        first = await cache.get(["1"], now=T0)
        fetch.fail = True
        self.assertEqual(await cache.get(["1"], now=T0 + 20), first)
        fetch.fail = False
        got = await cache.get(["1"], now=T0 + 60)
        self.assertEqual(fetch.calls[-1], (("1",), T0 - 40, T0 + 60), "from where it got to")
        self.assertEqual(got["1"][-31:], full(["1"], T0 + 60)["1"])

    async def test_a_new_players_failure_fetches_them_whole_again(self):
        fetch = FakeFetch()
        cache = SeriesCache(fetch, 600, STEP)
        fetch.fail = True
        self.assertEqual(await cache.get(["1"], now=T0), {})
        fetch.fail = False
        await cache.get(["1"], now=T0 + 20)
        self.assertEqual(fetch.calls[-1], (("1",), T0 + 20 - 600, T0 + 20))

    async def test_a_long_gap_starts_over(self):
        fetch = FakeFetch()
        cache = SeriesCache(fetch, 600, STEP)
        await cache.get(["1"], now=T0)
        got = await cache.get(["1"], now=T0 + 3600)
        self.assertEqual(fetch.calls[-1], (("1",), T0 + 3000, T0 + 3600))
        self.assertEqual(got, full(["1"], T0 + 3600))

    async def test_a_player_with_no_new_data_keeps_the_old(self):
        fetch = FakeFetch()
        cache = SeriesCache(fetch, 600, STEP)
        await cache.get(["1", "2"], now=T0)
        fetch.missing = {"2"}
        got = await cache.get(["1", "2"], now=T0 + 20)
        self.assertEqual(got["2"][-1][0], T0 - 60, "up to where the overlap starts")


class Recording(AsyncTestCase):
    def setUp(self):
        playerseries.reset_recording_check()
        self.addCleanup(playerseries.reset_recording_check)
        self.queries: list[tuple[str, float, int, float]] = []
        self.recorded_from: float | None = None
        self.recorded_until: float = math.inf

        async def fake(query, duration_s, step_s=20, *, end=None):
            self.queries.append((query, duration_s, step_s, end))
            if query.startswith("count("):
                if self.recorded_from is None:
                    return []
                start = end - duration_s
                ts = [t for t in range(int(start), int(end) + 1, step_s)
                      if self.recorded_from <= t <= self.recorded_until]
                return [{"metric": {}, "values": [[t, "5"] for t in ts]}] if ts else []
            return [{"metric": {"player_id": "1"}, "values": [[end, "2.5"]]}]

        patcher = unittest.mock.patch.object(playerseries, "get_prometheus_series", fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def last_series_query(self) -> str:
        return [q for q, *_ in self.queries if not q.startswith("count(")][-1]

    async def test_raw_without_the_rule(self):
        got = await playerseries.query_exp(["1"], "town", T0 - 600, T0, 20)
        self.assertEqual(got, {"1": [[T0, 2.5]]})
        self.assertIn("rf_player_stat_experience_total", self.last_series_query())

    async def test_recorded_only_when_it_covers_the_range(self):
        self.recorded_from = T0 - 3600
        with unittest.mock.patch.object(playerseries.time, "time", return_value=T0):
            await playerseries.query_exp(["1"], "town", T0 - 600, T0, 20)
            self.assertEqual(self.last_series_query(),
                             'sum by (player_id) (session_player:rf_player_stat_experience:rate30s'
                             '{player_id=~"1",session="town"})')
            await playerseries.query_exp(["1"], "town", T0 - 86400, T0, 576)
            self.assertIn("rf_player_stat_experience_total", self.last_series_query(), "older than the rule")
            await playerseries.query_exp(["1"], "town", T0 - 1800, T0, 24)
            self.assertIn("avg_over_time(session_player:rf_player_stat_experience:rate30s", self.last_series_query())
        self.assertEqual(sum(q.startswith("count(") for q, *_ in self.queries), 1, "checked once")

    async def test_a_stopped_rule_is_not_used(self):
        self.recorded_from = T0 - 7200
        self.recorded_until = T0 - 3600
        with unittest.mock.patch.object(playerseries.time, "time", return_value=T0):
            await playerseries.query_exp(["1"], "town", T0 - 600, T0, 20)
        self.assertIn("rf_player_stat_experience_total", self.last_series_query())

    async def test_rechecked_after_the_interval(self):
        with unittest.mock.patch.object(playerseries.time, "time", return_value=T0):
            await playerseries.query_exp(["1"], "town", T0 - 600, T0, 20)
        self.recorded_from = T0
        later = T0 + playerseries.RECORDING_CHECK_S + 1
        with unittest.mock.patch.object(playerseries.time, "time", return_value=later):
            await playerseries.query_exp(["1"], "town", later - 600, later, 20)
        self.assertIn("rate30s", self.last_series_query())

    async def test_failure_returns_none(self):
        async def broken(*a, **k):
            raise OSError("down")
        with unittest.mock.patch.object(playerseries, "get_prometheus_series", broken),                 self.assertLogs("bot.playerseries", "WARNING"):
            self.assertIsNone(await playerseries.query_exp(["1"], "town", T0 - 600, T0, 20))
            self.assertIsNone(await playerseries.query_combat("rf_x", ["1"], "town", T0 - 600, T0, 20))
        self.assertEqual(await playerseries.query_exp([], "town", T0 - 600, T0, 20), {})


if __name__ == "__main__":
    unittest.main()
