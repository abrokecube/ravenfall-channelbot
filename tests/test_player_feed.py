"""`PlayerFeed`'s own queries and wakeups (`bot/playerfeed.py`).

The polling schedule and offline payloads are in `test_player_page.py`.
"""

from __future__ import annotations

import asyncio
import time
import unittest.mock
from types import SimpleNamespace

from async_case import AsyncTestCase

from bot import playerfeed, playerseries
from bot.playerfeed import HISTORY_TOPIC, TOPIC, PlayerFeed
from test_query_players import _v0983_row

# The graphs beyond EXP, DPS, HPS and state, all empty (`playerlist.EXTRA_SERIES_POINTS`).
NO_EXTRA = {"coins": [], "kills": [], "rest": [], "level": []}

MULT = {"multiplier": 2, "timeleft": 60, "eventname": "x"}


class Town:
    """An `RFChannel` with only what the feed uses."""

    def __init__(self, *names: str):
        self.channel_name = "Town1"
        self.link = SimpleNamespace(platforms=("twitch",))
        self.rows: list[dict] | None = [_v0983_row(name=n, id=n) for n in names]
        self.multiplier: dict | None = None
        self.tower: dict | None = None
        self.event_text = "No active event."
        self.restarting = False
        self.queries: list[tuple[str, dict]] = []
        self.players_gate: asyncio.Event | None = None
        self.answers: dict[str, dict | None] = {"multiplier": MULT, "village": {"boost": "Mining 20%"}, "tower": None,
                                                "mangrove": None}
        # v0.9.8.4a games have the `mangrove` table.
        self.has_mangrove_table = False

    def join(self, name: str) -> None:
        assert self.rows is not None
        self.rows.append(_v0983_row(name=name, id=name))

    def is_restarting(self) -> bool:
        return self.restarting

    async def get_players(self, **freshness):
        self.queries.append(("players", freshness))
        if self.players_gate is not None:
            await self.players_gate.wait()
        return None if self.rows is None else list(self.rows)

    async def get_one_row(self, table: str, *args, **freshness):
        self.queries.append((table, freshness))
        return self.answers[table]

    async def get_tower(self):
        return await self.get_one_row("tower")

    async def get_mangrove(self, **freshness):
        if not self.has_mangrove_table:
            return None
        return await self.get_one_row("mangrove", **freshness)

    def tables(self) -> list[str]:
        return [t for t, _ in self.queries]


class FakePrometheus:
    """Stands in for `playerseries.query_exp`, `query_combat`, `query_state`,
    `query_player` and `query_levels_gained`."""

    def __init__(self):
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.delay = 0.0
        self.fail = False

    async def _answer(self, metric, ids, start, end):
        self.calls.append((metric, tuple(ids)))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            return None
        return {i: [[end, 1.0]] for i in ids}

    async def query_exp(self, ids, session, start, end, step_s, **kwargs):
        return await self._answer("exp", ids, start, end)

    async def query_combat(self, metric, ids, session, start, end, step_s, **kwargs):
        return await self._answer(metric, ids, start, end)

    async def query_state(self, ids, session, start, end, step_s, **kwargs):
        return await self._answer("state", ids, start, end)

    async def query_player(self, kind, ids, session, start, end, step_s, **kwargs):
        return await self._answer(kind, ids, start, end)

    async def query_town(self, kind, session, start, end, step_s, **kwargs):
        self.calls.append(("town:" + kind, ()))
        if self.fail:
            return None
        return {
            "players": {"players": [[end, 3.0]]},
            "exp": {"exp": [[end, 100.0]]},
            "places": {"place:Home": [[end, 2.0]]},
            "skills": {"skill:mining": [[end, 50.0]]},
            "events": {"events": [[end, 3.0]]},
            "mult": {"mult": [[end - 20, 1.0], [end, 100.0]]},
        }[kind]

    async def query_levels_gained(self, session):
        self.calls.append(("levels", ()))
        return None if self.fail else {"amy": {"mining": 2}}

    def exp_calls(self) -> list[tuple[str, ...]]:
        return [ids for metric, ids in self.calls if metric == "exp"]


class FeedCase(AsyncTestCase):
    def setUp(self):
        self.town = Town("amy", "bob")
        self.manager = SimpleNamespace(channels=[self.town], town_shutdown=SimpleNamespace(held=set()))
        self.prom = FakePrometheus()
        for name in ("query_exp", "query_combat", "query_state", "query_player", "query_levels_gained",
                     "query_town"):
            patcher = unittest.mock.patch.object(playerseries, name, getattr(self.prom, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.published: list[tuple[str, str, object]] = []
        self.feed = PlayerFeed(
            self.manager, publish=lambda t, k, p: self.published.append((t, k, p)) or True,
            demand=lambda: set(), history_demand=lambda: set(), enabled=lambda: True,
            subscribe_demand=lambda listener: (lambda: None), series_timeout=0.2,
        )


class Fetch(FeedCase):
    async def test_a_payload_with_the_live_graphs(self):
        payload = await self.feed.fetch(self.town)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual([r["name"] for r in payload["rows"]], ["amy", "bob"])
        self.assertTrue(payload["rows"][0]["series"]["exp"])
        self.assertTrue(payload["rows"][0]["series"]["state"], "the event strip's states")
        self.assertIn("state", [m for m, _ in self.prom.calls])
        self.assertEqual(self.town.queries[0], ("players", {"max_age": playerfeed.PLAYERS_MAX_AGE_S}))
        self.assertEqual(payload["header"]["multiplier"].split(",")[0], "2x")
        self.assertEqual(payload["header"]["boosts"], "Mining 20%")

    async def test_the_new_graphs_and_levels_gained(self):
        payload = await self.feed.fetch(self.town)
        kinds = {m for m, _ in self.prom.calls}
        self.assertTrue({"coins", "kills", "rest", "level", "levels"} <= kinds)
        self.assertTrue(payload["rows"][0]["series"]["level"])
        payload = await self.feed.fetch(self.town)
        self.assertEqual(payload["rows"][0]["cells"]["levels"], "+2 Mining")
        self.assertEqual([m for m, _ in self.prom.calls].count("levels"), 1, "once per LEVELS_REFRESH_S")

    async def test_the_town_graphs(self):
        payload = await self.feed.fetch(self.town)
        graphs = payload["town_graphs"]
        self.assertEqual(set(graphs), {"players", "exp", "place:Home", "place:Elsewhere", "skill:mining", "events",
                                       "mult"})
        self.assertEqual(graphs["mult"][-1][1], 100, "the multiplier, exact")
        self.assertEqual(graphs["place:Elsewhere"][-1][1], 1.0, "the players less those on an island")
        history = await self.feed.fetch_history("town1", self.town, 3600)
        self.assertIn("players", history["town_graphs"])

    async def test_failed_levels_are_retried_sooner(self):
        now = [0.0]
        self.feed.clock = lambda: now[0]
        self.prom.fail = True
        await self.feed.fetch(self.town)
        await asyncio.sleep(0)
        now[0] = playerfeed.LEVELS_RETRY_S - 1
        await self.feed.fetch(self.town)
        self.assertEqual([m for m, _ in self.prom.calls].count("levels"), 1)
        now[0] = playerfeed.LEVELS_RETRY_S
        await self.feed.fetch(self.town)
        self.assertEqual([m for m, _ in self.prom.calls].count("levels"), 2)

    async def test_no_kills_graph_before_the_combat_columns(self):
        self.town.rows = [dict(r) for r in self.town.rows or []]
        for r in self.town.rows:
            del r["intower"]
        await self.feed.fetch(self.town)
        kinds = {m for m, _ in self.prom.calls}
        self.assertNotIn("kills", kinds)
        self.assertIn("coins", kinds)

    async def test_uses_the_towns_multiplier_and_tower(self):
        self.town.multiplier = dict(MULT, multiplier=3)
        self.town.tower = {"active": False}
        payload = await self.feed.fetch(self.town)
        self.assertEqual(self.town.tables(), ["players", "village"])
        self.assertTrue(payload["header"]["multiplier"].startswith("3x"))

    async def test_queries_the_tower_only_when_the_town_has_none(self):
        await self.feed.fetch(self.town)
        self.assertIn("tower", self.town.tables())

    async def test_banana_island_events_in_the_header(self):
        payload = await self.feed.fetch(self.town)
        self.assertNotIn("mangrove", self.town.tables(), "older games have no mangrove table")
        self.assertEqual(payload["header"]["mangrove"], ["No pirates or treasure"])
        self.town.has_mangrove_table = True
        self.town.answers["mangrove"] = {"treasure": {"running": True, "finder": "amy", "diggers": 2,
                                                      "digging": 2, "progress": 0.5}}
        payload = await self.feed.fetch(self.town)
        self.assertIn(("mangrove", {"max_age": playerfeed.MANGROVE_MAX_AGE_S}), self.town.queries)
        self.assertEqual(payload["header"]["mangrove"],
                         ["TREASURE HUNT – Map found by amy – Diggers: 2 – Dug: 50% – !dig to help"])

    async def test_a_missed_multiplier_or_village_keeps_the_last(self):
        await self.feed.fetch(self.town)
        self.town.answers.update(multiplier=None, village=None)
        payload = await self.feed.fetch(self.town)
        self.assertIsNotNone(payload, "the town answered players")
        self.assertTrue(payload["header"]["multiplier"].startswith("2x"))
        self.assertEqual(payload["header"]["boosts"], "Mining 20%")

    async def test_a_missed_village_before_any_is_empty(self):
        self.town.answers.update(multiplier=None, village=None)
        payload = await self.feed.fetch(self.town)
        self.assertEqual(payload["header"]["multiplier"], "1x")
        self.assertEqual(payload["header"]["boosts"], "none")

    async def test_none_only_when_players_fail_or_the_town_is_down(self):
        self.town.rows = None
        self.assertIsNone(await self.feed.fetch(self.town))
        self.town.rows = []
        self.town.restarting = True
        self.assertIsNone(await self.feed.fetch(self.town))
        self.town.restarting = False
        self.manager.town_shutdown.held.add(self.town)
        self.assertIsNone(await self.feed.fetch(self.town))

    async def test_slow_prometheus_sends_the_cached_graphs(self):
        first = await self.feed.fetch(self.town)
        self.prom.delay = 5
        start = time.monotonic()
        with self.assertLogs("bot.playerfeed", "WARNING"):
            second = await self.feed.fetch(self.town)
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual([r["series"] for r in second["rows"]], [r["series"] for r in first["rows"]])

    async def test_slow_prometheus_before_any_graphs(self):
        self.prom.delay = 5
        with self.assertLogs("bot.playerfeed", "WARNING"):
            payload = await self.feed.fetch(self.town)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["rows"][0]["series"], {"exp": [], "dps": [], "hps": [], "state": [], **NO_EXTRA})

    async def test_failed_prometheus_keeps_the_graphs(self):
        first = await self.feed.fetch(self.town)
        self.prom.fail = True
        second = await self.feed.fetch(self.town)
        self.assertEqual([r["series"] for r in second["rows"]], [r["series"] for r in first["rows"]])

    async def test_graphs_go_with_the_players_query(self):
        await self.feed.fetch(self.town)
        calls = len(self.prom.calls)
        self.town.players_gate = asyncio.Event()
        fetching = asyncio.ensure_future(self.feed.fetch(self.town))
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertGreater(len(self.prom.calls), calls, "Prometheus asked before players answered")
        self.town.players_gate.set()
        payload = await fetching
        self.assertEqual(len(payload["rows"]), 2)
        self.assertEqual(self.prom.exp_calls()[-1], ("amy", "bob"), "partial refresh, once")
        self.assertEqual(len(self.prom.exp_calls()), 2)

    async def test_a_new_player_is_fetched_alone(self):
        await self.feed.fetch(self.town)
        self.town.join("cat")
        payload = await self.feed.fetch(self.town)
        self.assertEqual(self.prom.exp_calls(), [("amy", "bob"), ("amy", "bob"), ("cat",)])
        self.assertTrue(all(r["series"]["exp"] for r in payload["rows"]))

    async def test_a_leaver_is_dropped(self):
        await self.feed.fetch(self.town)
        assert self.town.rows is not None
        self.town.rows.pop()
        payload = await self.feed.fetch(self.town)
        self.assertEqual([r["name"] for r in payload["rows"]], ["amy"])
        self.assertEqual(set(self.feed._series[("town1", "exp", playerfeed.EXP_SERIES_S)].cached(["amy", "bob"])),
                         {"amy"})


class Wakeups(FeedCase):
    async def settle(self):
        for _ in range(10):
            await asyncio.sleep(0)

    async def test_demand_wakes_the_feed(self):
        listeners: list = []
        removed: list = []

        def subscribe(listener):
            listeners.append(listener)
            return lambda: removed.append(listener)

        demand: set[str] = set()
        fetched: list[str] = []

        async def fetch(channel):
            fetched.append(channel.channel_name)
            return {"rows": []}

        feed = PlayerFeed(
            self.manager, publish=lambda *a: True, demand=lambda: demand, enabled=lambda: True,
            history_demand=lambda: set(), fetch=fetch, subscribe_demand=subscribe, tick=3600,
        )
        feed.start()
        self.addAsyncCleanup(feed.stop)
        await self.settle()
        self.assertEqual(len(listeners), 1)
        self.assertEqual(fetched, [])

        demand.add("town1")
        listeners[0](TOPIC, frozenset(demand))
        listeners[0](TOPIC, frozenset(demand))  # A burst ticks once
        listeners[0]("ai.jobs", frozenset({"all"}))  # Other topics don't
        await self.settle()
        self.assertEqual(fetched, ["Town1"], "polled without waiting for the tick")
        self.assertEqual(feed.wakeups, 1)

        await feed.stop()
        self.assertEqual(removed, listeners)
        listeners[0](TOPIC, frozenset(demand))
        await self.settle()
        self.assertEqual(feed.wakeups, 1, "nothing after stop")

    async def test_history_comes_right_after_the_first_poll(self):
        histories: list[str] = []
        gate = asyncio.Event()

        async def fetch(channel):
            await gate.wait()
            feed._characters["town1"] = []
            return {"rows": []}

        async def fetch_history(town, channel, range_s):
            histories.append(town)
            return {"range": range_s} if town in feed._characters else None

        feed = PlayerFeed(
            self.manager, publish=lambda t, k, p: self.published.append((t, k, p)) or True,
            demand=lambda: {"town1"}, history_demand=lambda: {"town1@3600"}, enabled=lambda: True,
            fetch=fetch, fetch_history=fetch_history, subscribe_demand=lambda listener: (lambda: None),
            clock=lambda: 1000.0,
        )
        self.addAsyncCleanup(feed.stop)
        feed.tick()
        await self.settle()
        self.assertEqual(histories, ["town1"])
        self.assertEqual([p for p in self.published if p[0] == HISTORY_TOPIC], [])
        gate.set()
        await self.settle()
        self.assertEqual(histories, ["town1", "town1"], "no min_gap wait")
        self.assertIn((HISTORY_TOPIC, "town1@3600", {"range": 3600}), self.published)

        # Later polls don't fetch the history again before its refresh.
        feed._polls.clear()
        feed._next_due["town1"] = 0
        feed.tick()
        await self.settle()
        self.assertEqual(len(histories), 2)


if __name__ == "__main__":
    unittest.main()
