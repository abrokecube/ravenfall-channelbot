"""The player graph series: incremental caches and the EXP recording rule (`bot/playerseries.py`)."""

from __future__ import annotations

import asyncio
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

    async def test_reuse_fetches_only_new_players_within_the_step(self):
        fetch = FakeFetch()
        clock = [100.0]
        cache = SeriesCache(fetch, 600, STEP, clock=lambda: clock[0])
        await cache.get(["1", "2"], now=T0 + 3)
        clock[0] += 2
        got = await cache.get(["1", "2", "3"], now=T0 + 5, reuse_s=5)
        self.assertEqual(fetch.calls[1:], [(("3",), T0 - 600, T0)], "1 and 2 were just fetched")
        self.assertEqual(got, full(["1", "2", "3"], T0))
        self.assertEqual((cache.full_fetches, cache.partial_fetches), (2, 0))

        clock[0] += 10
        await cache.get(["1", "2", "3"], now=T0 + 7, reuse_s=5)
        self.assertEqual(fetch.calls[-1], (("1", "2", "3"), T0 - 40, T0), "too long ago: refreshed")
        await cache.get(["1"], now=T0 + 27, reuse_s=5)
        self.assertEqual(fetch.calls[-1], (("1",), T0 - 40, T0 + 20), "a new step: refreshed")

    async def test_cached_never_fetches(self):
        fetch = FakeFetch()
        cache = SeriesCache(fetch, 600, STEP)
        self.assertEqual(cache.cached(["1"]), {})
        await cache.get(["1", "2"], now=T0)
        self.assertEqual(cache.cached(["2", "9"]), {"2": full(["2"], T0)["2"]})
        self.assertEqual(len(fetch.calls), 1)

    async def test_a_player_with_no_new_data_keeps_the_old(self):
        fetch = FakeFetch()
        cache = SeriesCache(fetch, 600, STEP)
        await cache.get(["1", "2"], now=T0)
        fetch.missing = {"2"}
        got = await cache.get(["1", "2"], now=T0 + 20)
        self.assertEqual(got["2"][-1][0], T0 - 60, "up to where the overlap starts")

    async def test_a_range_of_part_steps_stays_on_the_grid(self):
        # The live graphs' cache spans 670 s at 20 s steps: a whole fetch from
        # T0 - 670 would put its points 10 s off the refreshes' grid.
        fetch = FakeFetch()
        cache = SeriesCache(fetch, 670, STEP)
        await cache.get(["1"], now=T0)
        self.assertEqual(fetch.calls[-1], (("1",), T0 - 680, T0), "rounded up to whole steps")
        got = await cache.get(["1", "2"], now=T0 + 20)
        self.assertTrue(all(t % STEP == 0 for s in got.values() for t, _ in s), got)

    async def test_a_loading_freeze_fills_once_the_points_after_it_come(self):
        # The exporter leaves a town out while its game freezes: no points from T0 + 20 on.
        fetch = FakeFetch()
        frozen = [T0 + 20, T0 + 80]

        async def fetch_with_hole(ids, start, end):
            got = await fetch(ids, start, end)
            return {i: [p for p in s if not frozen[0] <= p[0] <= frozen[1]] for i, s in got.items()}

        cache = SeriesCache(fetch_with_hole, 600, STEP, fill=playerseries.LINEAR)
        await cache.get(["1"], now=T0)
        got = await cache.get(["1"], now=T0 + 60)
        self.assertEqual(got["1"][-1][0], T0, "a gap at the end stays open")
        got = await cache.get(["1"], now=T0 + 120)
        times = [t for t, _ in got["1"]]
        self.assertEqual(times[-7:], list(range(T0, T0 + 121, STEP)), "filled on the grid")
        a, b = value("1", T0), value("1", T0 + 100)
        self.assertAlmostEqual(dict(map(tuple, got["1"]))[T0 + 40], a + (b - a) * 0.4)
        self.assertEqual(cache.cached(["1"]), got)
        self.assertNotIn(T0 + 40, [t for t, _ in cache._series["1"]], "the cache keeps what it fetched")


class Bridge(unittest.TestCase):
    def test_a_short_gap_gets_a_line(self):
        s = [[0, 0.0], [20, 2.0], [80, 8.0], [100, 10.0]]
        self.assertEqual(playerseries.bridge(s, 20), [[t, t / 10] for t in range(0, 101, 20)])

    def test_hold_keeps_the_value_before(self):
        s = [[0, 1.0], [60, 5.0]]
        self.assertEqual(playerseries.bridge(s, 20, playerseries.HOLD), [[0, 1.0], [20, 1.0], [40, 1.0], [60, 5.0]])

    def test_a_long_gap_and_the_ends_stay(self):
        s = [[100, 1.0], [100 + playerseries.BRIDGE_S + 20, 2.0]]
        self.assertEqual(playerseries.bridge(s, 20), s, "longer than a freeze: a restart, say")
        self.assertEqual(playerseries.bridge([], 20), [])
        self.assertEqual(playerseries.bridge([[0, 1.0]], 20), [[0, 1.0]])

    def test_a_long_step_has_no_gaps_to_fill(self):
        s = [[0, 1.0], [300, 2.0]]
        self.assertEqual(playerseries.bridge(s, 150), s)


class Recording(AsyncTestCase):
    def setUp(self):
        playerseries.reset_recording_check()
        self.addCleanup(playerseries.reset_recording_check)
        self.queries: list[tuple[str, float, int, float]] = []
        self.timeouts: list[float | None] = []
        self.recorded_from: float | None = None
        self.recorded_until: float = math.inf
        self.players = ["1"]
        # When set, the count query waits for it.
        self.count_gate: asyncio.Event | None = None
        self.count_fails = False

        async def fake(query, duration_s, step_s=20, *, end=None, timeout=None):
            self.queries.append((query, duration_s, step_s, end))
            self.timeouts.append(timeout)
            if query.startswith("count("):
                if self.count_gate is not None:
                    await self.count_gate.wait()
                if self.count_fails:
                    raise OSError("down")
                if self.recorded_from is None:
                    return []
                start = end - duration_s
                ts = [t for t in range(int(start), int(end) + 1, step_s)
                      if self.recorded_from <= t <= self.recorded_until]
                return [{"metric": {}, "values": [[t, "5"] for t in ts]}] if ts else []
            return [{"metric": {"player_id": p}, "values": [[end, "2.5"]]} for p in self.players]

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

    def count_queries(self) -> int:
        return sum(q.startswith("count(") for q, *_ in self.queries)

    async def test_concurrent_callers_share_one_check(self):
        self.recorded_from = T0 - 3600
        self.count_gate = asyncio.Event()
        with unittest.mock.patch.object(playerseries.time, "time", return_value=T0):
            calls = [asyncio.ensure_future(playerseries.query_exp(["1"], "town", T0 - 600, T0, 20))
                     for _ in range(3)]
            await asyncio.sleep(0)
            self.count_gate.set()
            await asyncio.gather(*calls)
        self.assertEqual(self.count_queries(), 1)
        series = [q for q, *_ in self.queries if not q.startswith("count(")]
        self.assertEqual(len(series), 3)
        self.assertTrue(all("rate30s" in q for q in series), "none answered before the check")
        self.assertEqual(self.timeouts[0], playerseries.RECORDING_CHECK_TIMEOUT_S)

    async def test_a_caller_that_gives_up_leaves_the_check_running(self):
        self.recorded_from = T0 - 3600
        self.count_gate = asyncio.Event()
        with unittest.mock.patch.object(playerseries.time, "time", return_value=T0):
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(playerseries.exp_recording_since(), 0.01)
            waiter = asyncio.ensure_future(playerseries.exp_recording_since())
            await asyncio.sleep(0)
            self.count_gate.set()
            self.assertEqual(await waiter, T0 - 3600)
        self.assertEqual(self.count_queries(), 1)

    async def test_a_failed_check_is_retried_sooner(self):
        self.count_fails = True
        with self.assertLogs("bot.playerseries", "WARNING"):
            self.assertIsNone(await playerseries.exp_recording_since(T0))
        self.count_fails = False
        self.recorded_from = T0 - 3600
        self.assertIsNone(await playerseries.exp_recording_since(T0 + playerseries.RECORDING_RETRY_S - 1))
        self.assertEqual(self.count_queries(), 1)
        self.assertIsNotNone(await playerseries.exp_recording_since(T0 + playerseries.RECORDING_RETRY_S))
        self.assertEqual(self.count_queries(), 2)

    async def test_a_whole_town_selects_its_session(self):
        few = [str(i) for i in range(playerseries.ID_REGEX_MAX)]
        many = [str(i) for i in range(playerseries.ID_REGEX_MAX + 1)]
        self.players = [*many, "999"]  # 999 is in the session but wasn't asked for
        got = await playerseries.query_exp(few, "town", T0 - 600, T0, 20)
        self.assertIn('player_id=~"0|1|', self.last_series_query())
        self.assertEqual(set(got), set(few))
        got = await playerseries.query_exp(many, "town", T0 - 600, T0, 20)
        self.assertNotIn("player_id=", self.last_series_query())
        self.assertIn('{session="town",stat!="health"}', self.last_series_query())
        self.assertEqual(set(got), set(many))
        got = await playerseries.query_combat("rf_x", many, "town", T0 - 600, T0, 20)
        self.assertEqual(self.last_series_query(), 'max by (player_id) (rf_x{session="town"})')
        self.assertEqual(set(got), set(many))
        self.assertEqual(playerseries.combat_query("rf_x", ["a", "b"], "town", 60),
                         'max by (player_id) (avg_over_time(rf_x{player_id=~"a|b",session="town"}[60s]))')
        self.assertEqual(playerseries.exp_query(many, "town", 60, True),
                         "sum by (player_id) (avg_over_time("
                         'session_player:rf_player_stat_experience:rate30s{session="town"}[60s]))')

    async def test_state_codes_keep_the_highest_in_each_step(self):
        self.assertEqual(
            playerseries.state_query(["a", "b"], "town", 576),
            'max by (player_id) (max_over_time(session_player:rf_player_place:code'
            '{player_id=~"a|b",session="town"}[576s]))')
        self.assertIn("[10s]", playerseries.state_query(["a"], "town", 5), "never under the rule's interval")
        many = [str(i) for i in range(playerseries.ID_REGEX_MAX + 1)]
        self.players = [*many, "999"]
        got = await playerseries.query_state(many, "town", T0 - 600, T0, 20)
        self.assertNotIn("player_id=", self.last_series_query())
        self.assertEqual(set(got), set(many))
        self.assertEqual(await playerseries.query_state([], "town", T0 - 600, T0, 20), {})

        async def broken(*a, **k):
            raise OSError("down")
        with unittest.mock.patch.object(playerseries, "get_prometheus_series", broken),                 self.assertLogs("bot.playerseries", "WARNING"):
            self.assertIsNone(await playerseries.query_state(["1"], "town", T0 - 600, T0, 20))

    async def test_player_kinds(self):
        q = playerseries.player_query
        sel = 'rf_player_coins_total{player_id=~"a",session="town"}'
        self.assertEqual(q("coins", ["a"], "town", 20),
                         f"max by (player_id) (clamp_min({sel} - {sel} offset 60s, 0)) * 60.0",
                         "gains over a minute, as coins/hour, never below 0 (spending)")
        self.assertIn("offset 576s, 0)) * 6.25", q("coins", ["a"], "town", 576), "a long step is its own window")
        self.assertIn("rf_player_kills_total", q("kills", ["a"], "town", 20))
        self.assertTrue(q("kills", ["a"], "town", 20).endswith(" * 1.0"), "kills/minute over a minute")
        self.assertEqual(q("rest", ["a"], "town", 20),
                         'max by (player_id) (rf_player_rested_time_seconds{player_id=~"a",session="town"})')
        self.assertIn("avg_over_time(", q("rest", ["a"], "town", 60))
        self.assertEqual(q("level", ["a"], "town", 20),
                         'sum by (player_id) (max_over_time('
                         'rf_player_stat_base_level{player_id=~"a",session="town"}[30s]))')
        with self.assertRaises(ValueError):
            q("nope", ["a"], "town", 20)

        many = [str(i) for i in range(playerseries.ID_REGEX_MAX + 1)]
        self.players = [*many, "999"]
        got = await playerseries.query_player("level", many, "town", T0 - 600, T0, 20)
        self.assertNotIn("player_id=", self.last_series_query())
        self.assertEqual(set(got), set(many))
        self.assertEqual(await playerseries.query_player("coins", [], "town", T0 - 600, T0, 20), {})

        async def broken(*a, **k):
            raise OSError("down")
        with unittest.mock.patch.object(playerseries, "get_prometheus_series", broken), \
                self.assertLogs("bot.playerseries", "WARNING"):
            self.assertIsNone(await playerseries.query_player("rest", ["1"], "town", T0 - 600, T0, 20))

    async def test_levels_gained(self):
        asked: list[str] = []

        async def instant(query, *, timeout=None):
            asked.append(query)
            return [
                {"metric": {"player_id": "a", "stat": "mining"}, "value": [T0, "3"]},
                {"metric": {"player_id": "a", "stat": "attack"}, "value": [T0, "1"]},
                {"metric": {"player_id": "b", "stat": "fishing"}, "value": [T0, "1"]},
                {"metric": {"player_id": "c", "stat": "fishing"}, "value": [T0, "0"]},
                {"metric": {"stat": "fishing"}, "value": [T0, "4"]},
                {"metric": {"player_id": "d", "stat": "fishing"}, "value": [T0, "NaN?"]},
            ]
        with unittest.mock.patch.object(playerseries, "get_prometheus_instant", instant):
            got = await playerseries.query_levels_gained("town")
        self.assertEqual(got, {"a": {"mining": 3, "attack": 1}, "b": {"fishing": 1}})
        self.assertIn('rf_player_stat_base_level{session="town"}', asked[0])
        self.assertIn("[24h:5m]", asked[0])

        async def broken(*a, **k):
            raise OSError("down")
        with unittest.mock.patch.object(playerseries, "get_prometheus_instant", broken), \
                self.assertLogs("bot.playerseries", "WARNING"):
            self.assertIsNone(await playerseries.query_levels_gained("town"))

    def test_town_queries(self):
        q = playerseries.town_query
        self.assertEqual(q("players", "town", 20), 'max(rf_players_in_session{session="town"})')
        self.assertEqual(q("players", "town", 60), 'max(avg_over_time(rf_players_in_session{session="town"}[60s]))')
        self.assertEqual(q("exp", "town", 20), 'sum(rate(rf_session_experience_total{session="town"}[60s])) * 3600')
        self.assertIn("[576s]", q("exp", "town", 576), "a long step is its own window")
        self.assertIn('sum by (stat)', q("skills", "town", 20))
        self.assertIn('"name", "Sailing"', q("places", "town", 20))
        self.assertIn("rf_dungeon_is_gate", q("events", "town", 20))
        self.assertEqual(q("mult", "town", 20), 'max(last_over_time(rf_multiplier_value{session="town"}[20s]))')
        self.assertIn("[576s]", q("mult", "town", 576))
        self.assertEqual(playerseries.town_series_ids("mult"), ["mult"])
        self.assertEqual(len(playerseries.town_series_ids("skills")), 18)
        self.assertEqual(playerseries.town_series_ids("places")[-1], "place:Sailing")
        self.assertEqual(playerseries.town_series_ids("exp"), ["exp"])

    def test_town_events(self):
        flags = {
            "towerboss": [[0, 1], [20, 1], [40, 1], [60, 1], [80, 0]],
            "raid": [[0, 0], [20, 1], [40, 1], [60, 0], [80, 0]],
            "break": [[0, 0], [20, 0], [40, 1], [60, 0], [80, 1]],
            "dungeon": [[0, 0], [20, 0], [40, 0], [60, 1], [80, 0]],
            "gate": [[60, 1]],
        }
        code = playerseries.TOWN_EVENTS.index
        self.assertEqual(playerseries.town_events(flags),
                         [[0, code("towerboss")], [20, code("raid")], [40, code("break")], [60, code("gate")],
                          [80, 0.0]],
                         "a tower boss, a raid, its break, a gate; a break without a raid is nothing")

    def test_town_event_order(self):
        self.assertEqual(playerseries.TOWN_EVENTS,
                         ("", "ravebridge", "pirates", "towerboss", "raid", "break", "dungeon", "gate"))
        flags = {"ravebridge": [[0, 1], [20, 1]], "pirates": [[0, 1], [20, 1]], "towerboss": [[20, 1]]}
        self.assertEqual(playerseries.town_events(flags), [[0, 2.0], [20, 3.0]],
                         "pirates over Ravebridge, a tower boss over both")

    def test_town_event_query(self):
        query = playerseries.town_query("events", "town1", 20)
        self.assertIn('rf_tower_info{phase=~"Countdown|Fight",session="town1"}[20s]', query)
        self.assertIn('rf_mangrove_pirates_running{session="town1"}', query)
        self.assertNotIn("rf_tower_players_on_floors_total", query, "players on the floors is no event")

    async def test_query_town(self):
        answers = {
            "places": [
                {"metric": {"island": "Home", "name": "Home"}, "values": [[T0, "3"]]},
                {"metric": {"name": "Sailing"}, "values": [[T0, "1"]]},
                {"metric": {"island": "Nowhere", "name": "Nowhere"}, "values": [[T0, "9"]]},
            ],
            "players": [{"metric": {}, "values": [[T0 - 20, "4"], [T0, "5"]]}],
            "events": [
                {"metric": {"name": "raid"}, "values": [[T0, "1"]]},
                {"metric": {"name": "break"}, "values": [[T0, "0"]]},
            ],
        }
        asked = []

        async def series(query, range_s, step_s, *, end=None, timeout=None):
            asked.append(query)
            return answers[next(k for k in answers if (k == "places") == ("island" in query)
                                and (k == "events") == ("rf_raid" in query))]
        with unittest.mock.patch.object(playerseries, "get_prometheus_series", series):
            self.assertEqual(await playerseries.query_town("places", "town", T0 - 600, T0, 20),
                             {"place:Home": [[T0, 3.0]], "place:Sailing": [[T0, 1.0]]})
            self.assertEqual(await playerseries.query_town("players", "town", T0 - 600, T0, 20),
                             {"players": [[T0 - 20, 4.0], [T0, 5.0]]})
            self.assertEqual(await playerseries.query_town("events", "town", T0 - 600, T0, 20),
                             {"events": [[T0, float(playerseries.TOWN_EVENTS.index("raid"))]]})
            self.assertEqual(await playerseries.query_town("mult", "town", T0 - 600, T0, 20),
                             {"mult": [[T0 - 20, 4.0], [T0, 5.0]]}, "one series without a name")

        async def broken(*a, **k):
            raise OSError("down")
        with unittest.mock.patch.object(playerseries, "get_prometheus_series", broken),                 self.assertLogs("bot.playerseries", "WARNING"):
            self.assertIsNone(await playerseries.query_town("exp", "town", T0 - 600, T0, 20))

    async def test_timeouts_by_range(self):
        await playerseries.query_combat("rf_x", ["1"], "town", T0 - 600, T0, 20)
        await playerseries.query_combat("rf_x", ["1"], "town", T0 - 3600, T0, 24)
        await playerseries.query_combat("rf_x", ["1"], "town", T0 - 600, T0, 20, timeout=3.0)
        self.assertEqual(self.timeouts, [playerseries.SHORT_TIMEOUT_S, playerseries.LONG_TIMEOUT_S, 3.0])

    async def test_failure_returns_none(self):
        async def broken(*a, **k):
            raise OSError("down")
        with unittest.mock.patch.object(playerseries, "get_prometheus_series", broken),                 self.assertLogs("bot.playerseries", "WARNING"):
            self.assertIsNone(await playerseries.query_exp(["1"], "town", T0 - 600, T0, 20))
            self.assertIsNone(await playerseries.query_combat("rf_x", ["1"], "town", T0 - 600, T0, 20))
        self.assertEqual(await playerseries.query_exp([], "town", T0 - 600, T0, 20), {})


if __name__ == "__main__":
    unittest.main()
