"""Run with: python -m unittest tests.test_town_query

TownQuery (bot/clients/townquery.py): one town's queries, shared, cached, sent one
at a time, with backoff and pausing.
"""

import asyncio
import threading
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer

from bot.clients import townquery
from bot.clients.query import QueryClient, QueryOutcome
from bot.clients.session import close_session
from bot.clients.townquery import TownQuery, query_table
from tests.async_case import AsyncTestCase
from tests.test_channel_bugfixes import make_town

UNANSWERED = QueryOutcome(error="timeout", unanswered=True, timed_out=True)
BAD_QUERY = QueryOutcome(value="Failed to parse the following query", error="Failed to parse")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeClient:
    base_url = "http://town"

    def __init__(self):
        self.calls: list[str] = []
        self.loops: list[asyncio.AbstractEventLoop] = []
        self.replies: dict[str, object] = {}
        self.gate: asyncio.Event | None = None
        self.in_flight = 0
        self.max_in_flight = 0

    async def request(self, query: str, timeout: float) -> QueryOutcome:
        self.calls.append(query)
        self.loops.append(asyncio.get_running_loop())
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.gate is not None:
                await self.gate.wait()
            reply = self.replies.get(query, {"query": query, "n": len(self.calls)})
            return reply if isinstance(reply, QueryOutcome) else QueryOutcome(value=reply)
        finally:
            self.in_flight -= 1


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


class TownQueryCase(AsyncTestCase):
    def make(self, paused=None) -> TownQuery:
        self.client = FakeClient()
        self.clock = Clock()
        self.paused = False
        return TownQuery(self.client, "town", paused=paused or (lambda: self.paused), clock=self.clock)


class Sharing(TownQueryCase):
    async def test_callers_asking_at_once_share_one_request(self):
        q = self.make()
        self.client.gate = asyncio.Event()
        calls = [asyncio.create_task(q.get("select * from players")) for _ in range(5)]
        await settle()
        self.client.gate.set()
        results = await asyncio.gather(*calls)
        self.assertEqual(self.client.calls, ["select * from players"])
        self.assertTrue(all(r == results[0] for r in results))

    async def test_answers_are_kept_for_the_tables_age(self):
        q = self.make()
        first = await q.get("select * from players")
        self.clock.now += townquery.TABLE_MAX_AGE["players"] - 1
        self.assertEqual(await q.get("select   *  from players"), first)
        self.assertEqual(len(self.client.calls), 1)
        self.clock.now += 2
        await q.get("select * from players")
        self.assertEqual(len(self.client.calls), 2)

    async def test_fresh_and_newer_than_ask_again(self):
        q = self.make()
        await q.get("select * from session")
        self.clock.now += 0.1
        await q.get("select * from session", fresh=True)
        self.assertEqual(len(self.client.calls), 2)
        since = self.clock.now + 0.05
        self.clock.now += 0.1
        await q.get("select * from session", newer_than=since)
        self.assertEqual(len(self.client.calls), 3)
        await q.get("select * from session", newer_than=since)
        self.assertEqual(len(self.client.calls), 3)

    async def test_max_age_zero_needs_a_new_request(self):
        q = self.make()
        await q.get("select * from village")
        self.clock.now += 0.5
        await q.get("select * from village", max_age=0)
        self.assertEqual(len(self.client.calls), 2)

    async def test_a_request_waiting_its_turn_counts_as_fresh(self):
        q = self.make()
        self.client.gate = asyncio.Event()
        busy = asyncio.create_task(q.get("select * from players"))
        await settle()
        first = asyncio.create_task(q.get("select * from session", fresh=True))
        await settle()
        self.clock.now += 1
        second = asyncio.create_task(q.get("select * from session", fresh=True))
        await settle()
        self.client.gate.set()
        await asyncio.gather(busy, first, second)
        self.assertEqual(self.client.calls, ["select * from players", "select * from session"])

    async def test_a_request_sent_too_long_ago_is_not_joined(self):
        q = self.make()
        self.client.gate = asyncio.Event()
        old = asyncio.create_task(q.get("select * from session"))
        await settle()
        self.clock.now += 1
        new = asyncio.create_task(q.get("select * from session", fresh=True))
        await settle()
        self.client.gate.set()
        old_value, new_value = await asyncio.gather(old, new)
        self.assertEqual(len(self.client.calls), 2)
        self.assertNotEqual(old_value, new_value)

    async def test_failures_are_not_kept(self):
        q = self.make()
        self.client.replies["select * from tower"] = BAD_QUERY
        with self.assertLogs("bot.clients.query", "ERROR"):
            self.assertIsNone(await q.get("select * from tower"))
        del self.client.replies["select * from tower"]
        self.assertIsNotNone(await q.get("select * from tower"))
        self.assertEqual(len(self.client.calls), 2)

    async def test_empty_answers_are_kept_and_returned(self):
        q = self.make()
        self.client.replies["select * from players"] = {}
        self.assertEqual(await q.get("select * from players"), {})
        self.assertEqual(await q.get("select * from players"), {})
        self.assertEqual(len(self.client.calls), 1)

    async def test_invalidate_forgets_answers(self):
        q = self.make()
        await q.get("select * from session")
        q.invalidate()
        await q.get("select * from session")
        self.assertEqual(len(self.client.calls), 2)

    async def test_meters_is_never_queried(self):
        q = self.make()
        with self.assertLogs("bot.clients.townquery", "ERROR"):
            self.assertIsNone(await q.get("SELECT * FROM meters"))
        self.assertEqual(self.client.calls, [])

    def test_query_table(self):
        self.assertEqual(query_table("select * from Players where name = 'x'"), "players")
        self.assertEqual(query_table("select count(*) from equipment"), "equipment")
        self.assertIsNone(query_table("nonsense"))


class OneAtATime(TownQueryCase):
    async def test_only_one_request_is_in_flight(self):
        q = self.make()
        self.client.gate = asyncio.Event()
        tables = ["dungeon", "raid", "players", "village", "session"]
        calls = [asyncio.create_task(q.get(f"select * from {t}")) for t in tables]
        await settle()
        self.assertEqual(self.client.in_flight, 1)
        self.client.gate.set()
        await asyncio.gather(*calls)
        self.assertEqual(self.client.max_in_flight, 1)
        self.assertEqual(len(self.client.calls), len(tables))

    async def test_essential_requests_go_first(self):
        q = self.make()
        self.client.gate = asyncio.Event()
        calls = [asyncio.create_task(q.get("select * from players"))]
        await settle()
        calls.append(asyncio.create_task(q.get("select * from village")))
        calls.append(asyncio.create_task(q.get("select * from raid")))
        calls.append(asyncio.create_task(q.get("select * from session", essential=True)))
        await settle()
        self.client.gate.set()
        await asyncio.gather(*calls)
        self.assertEqual(self.client.calls[:2], ["select * from players", "select * from session"])

    async def test_joining_a_waiting_request_as_essential_moves_it_up(self):
        q = self.make()
        self.client.gate = asyncio.Event()
        calls = [asyncio.create_task(q.get("select * from players"))]
        await settle()
        calls.append(asyncio.create_task(q.get("select * from village")))
        calls.append(asyncio.create_task(q.get("select * from session")))
        await settle()
        calls.append(asyncio.create_task(q.get("select * from session", essential=True)))
        await settle()
        self.client.gate.set()
        await asyncio.gather(*calls)
        self.assertEqual(self.client.calls, ["select * from players", "select * from session", "select * from village"])

    async def test_a_caller_that_stops_waiting_leaves_the_request_to_the_others(self):
        q = self.make()
        self.client.gate = asyncio.Event()
        self.assertIsNone(await q.get("select * from players", timeout=0.01))
        later = asyncio.create_task(q.get("select * from players"))
        await settle()
        self.client.gate.set()
        self.assertIsNotNone(await later)
        self.assertEqual(len(self.client.calls), 1)
        self.assertIsNotNone(await q.get("select * from players"))
        self.assertEqual(len(self.client.calls), 1)

    async def test_a_cancelled_caller_does_not_block_the_queue(self):
        q = self.make()
        self.client.gate = asyncio.Event()
        busy = asyncio.create_task(q.get("select * from players"))
        await settle()
        waiting = asyncio.create_task(q.get("select * from village"))
        await settle()
        waiting.cancel()
        await settle()
        after = asyncio.create_task(q.get("select * from session"))
        await settle()
        self.client.gate.set()
        await asyncio.gather(busy, after)
        self.assertIn("select * from session", self.client.calls)


class Backoff(TownQueryCase):
    async def test_an_unanswered_query_holds_back_the_others(self):
        q = self.make()
        self.client.replies["select * from dungeon"] = UNANSWERED
        with self.assertLogs("bot.clients", "WARNING"):
            self.assertIsNone(await q.get("select * from dungeon"))
        self.assertIsNone(await q.get("select * from raid"))
        self.assertEqual(self.client.calls, ["select * from dungeon"])
        self.assertTrue(q.holding())

        # Essential queries still go out
        self.assertIsNotNone(await q.get("select * from session", essential=True))
        self.assertEqual(len(self.client.calls), 2)
        self.assertFalse(q.holding())
        self.assertIsNotNone(await q.get("select * from raid"))

    async def test_backoff_doubles_up_to_its_limit(self):
        q = self.make()
        self.client.replies["select * from session"] = UNANSWERED
        delays = []
        with self.assertLogs("bot.clients", "WARNING"):
            for _ in range(8):
                await q.get("select * from session", essential=True, fresh=True)
                delays.append(q.retry_at - self.clock.now)
                self.clock.now += 0.01
        self.assertEqual(delays[:5], [2, 4, 8, 16, 30])
        self.assertEqual(delays[-1], townquery.BACKOFF_MAX)

    async def test_the_town_is_asked_again_once_the_backoff_ends(self):
        q = self.make()
        self.client.replies["select * from raid"] = UNANSWERED
        with self.assertLogs("bot.clients", "WARNING"):
            await q.get("select * from raid")
        del self.client.replies["select * from raid"]
        self.clock.now += townquery.BACKOFF_BASE + 0.1
        with self.assertLogs("bot.clients.townquery", "INFO") as logs:
            self.assertIsNotNone(await q.get("select * from raid"))
        self.assertIn("answers queries again", logs.output[0])
        self.assertEqual(q.failures, 0)

    async def test_a_bad_query_is_not_a_town_that_stopped_answering(self):
        q = self.make()
        self.client.replies["select * from tower"] = BAD_QUERY
        with self.assertLogs("bot.clients.query", "ERROR"):
            await q.get("select * from tower")
        self.assertFalse(q.holding())

    async def test_requests_waiting_when_the_town_stops_answering_are_not_sent(self):
        q = self.make()
        self.client.gate = asyncio.Event()
        self.client.replies["select * from players"] = UNANSWERED
        first = asyncio.create_task(q.get("select * from players", suppress_timeout_error=True))
        await settle()
        queued = [asyncio.create_task(q.get(f"select * from {t}")) for t in ("village", "raid", "dungeon")]
        await settle()
        self.client.gate.set()
        with self.assertLogs("bot.clients", "WARNING"):
            results = await asyncio.gather(first, *queued)
        self.assertEqual(results, [None] * 4)
        self.assertEqual(self.client.calls, ["select * from players"])

    async def test_timeouts_can_be_quiet(self):
        q = self.make()
        self.client.replies["select * from session"] = UNANSWERED
        with self.assertLogs("bot.clients.townquery", "WARNING"), self.assertNoLogs("bot.clients.query", "ERROR"):
            await q.get("select * from session", suppress_timeout_error=True, essential=True)
        with self.assertLogs("bot.clients.townquery", "WARNING"), self.assertLogs("bot.clients.query", "ERROR"):
            await q.get("select * from session", essential=True, fresh=True)


class Paused(TownQueryCase):
    async def test_only_essential_queries_go_out_while_paused(self):
        q = self.make()
        self.paused = True
        self.assertIsNone(await q.get("select * from dungeon"))
        self.assertIsNotNone(await q.get("select * from session", essential=True))
        self.assertEqual(self.client.calls, ["select * from session"])
        self.paused = False
        self.assertIsNotNone(await q.get("select * from dungeon"))

    async def test_a_broken_pause_check_does_not_stop_queries(self):
        def broken():
            raise AttributeError("no lock")

        q = self.make(paused=broken)
        with self.assertLogs("bot.clients.townquery", "WARNING"):
            self.assertIsNotNone(await q.get("select * from dungeon"))


class Freezes(TownQueryCase):
    async def freeze(self, q, seconds, paused_from=False, paused_to=False):
        """The town stops answering for `seconds`, paused at its start or end as asked."""
        self.client.replies["select * from session"] = UNANSWERED
        self.paused = paused_from
        self.clock.now += 1  # after the last answer, which `fresh` would take otherwise
        with self.assertLogs("bot.clients", "WARNING"):
            await q.get("select * from session", essential=True, fresh=True)
        del self.client.replies["select * from session"]
        self.clock.now += seconds
        self.paused = paused_to
        with self.assertLogs("bot.clients.townquery", "INFO"):
            self.assertIsNotNone(await q.get("select * from session", essential=True, fresh=True))
        self.paused = False

    async def test_a_freeze_lasts_from_the_first_unanswered_request_to_the_answer(self):
        q = self.make()
        await self.freeze(q, 20)
        self.clock.now += 60
        await self.freeze(q, 31)
        self.assertEqual(q.recent_freezes(900), [20, 31])
        self.assertEqual(q.recent_freezes(30), [31])

    async def test_restarts_and_shutdowns_are_not_freezes(self):
        q = self.make()
        await self.freeze(q, 20, paused_from=True)
        await self.freeze(q, 20, paused_to=True)
        self.assertEqual(q.recent_freezes(900), [])

    async def test_a_restarted_game_starts_with_no_freezes(self):
        q = self.make()
        await self.freeze(q, 20)
        q.invalidate()
        self.assertEqual(q.recent_freezes(900), [])

    async def test_only_the_last_ones_are_kept(self):
        q = self.make()
        for i in range(townquery.FREEZES_KEPT + 3):
            await self.freeze(q, i)
        self.assertEqual(len(q.recent_freezes(10_000)), townquery.FREEZES_KEPT)


class OtherLoops(TownQueryCase):
    async def test_a_call_from_another_loop_runs_on_the_owning_loop(self):
        q = self.make()
        q.bind()
        main_loop = asyncio.get_running_loop()
        await q.get("select * from players")
        self.clock.now += 1

        async def from_another_loop():
            return await q.get("select * from players", fresh=True), await q.get("select * from players")

        fresh, cached = await asyncio.to_thread(asyncio.run, from_another_loop())
        self.assertEqual(fresh, cached)
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual(set(self.client.loops), {main_loop})

    async def test_a_dead_owner_loop_is_replaced(self):
        q = self.make()

        async def use():
            return await q.get("select * from session")

        await asyncio.to_thread(asyncio.run, use())
        self.assertIsNotNone(await q.get("select * from session", fresh=True))
        self.assertIs(self.client.loops[-1], asyncio.get_running_loop())

    async def test_callers_on_several_loops_share_one_request(self):
        q = self.make()
        q.bind()
        self.client.gate = asyncio.Event()
        started = threading.Barrier(3)

        async def ask():
            return await q.get("select * from players")

        def run():
            started.wait()
            return asyncio.run(ask())

        calls = [asyncio.to_thread(run) for _ in range(3)]
        gathered = asyncio.gather(*calls)
        for _ in range(100):
            await asyncio.sleep(0.01)
            if self.client.calls:
                break
        await asyncio.sleep(0.05)
        self.client.gate.set()
        results = await gathered
        self.assertEqual(len(self.client.calls), 1)
        self.assertTrue(all(r == results[0] for r in results))


class Town(AsyncTestCase):
    def make_town(self):
        town = make_town()
        town.query_client = QueryClient("http://game")
        self.client = FakeClient()
        town.game_query.client = self.client
        town.query_client = self.client
        self.players = [
            {"id": "a", "name": "ana", "training": "Mining"},
            {"id": "b", "name": "Bob", "training": "None"},
        ]
        self.client.replies["select * from players"] = self.players
        return town

    async def test_player_lookups_share_one_player_list(self):
        town = self.make_town()
        ana, bob, nobody = await asyncio.gather(
            town.get_player("ana"), town.get_player("bob"), town.get_player("nobody"),
        )
        self.assertEqual((ana["id"], bob["id"], nobody), ("a", "b", {}))
        self.assertEqual(self.client.calls, ["select * from players"])

    async def test_where_name_queries_come_from_the_player_list(self):
        town = self.make_town()
        self.assertEqual(await town.get_query("select * from players where name = 'ana'"), self.players[0])
        self.assertEqual(await town.get_query("select * from players"), self.players)
        self.assertEqual(self.client.calls, ["select * from players"])

    async def test_the_cached_player_list_sends_nothing(self):
        town = self.make_town()
        self.assertIsNone(town.cached_players())
        await town.get_players()
        self.assertEqual(town.cached_players(), self.players)
        self.assertEqual(self.client.calls, ["select * from players"])

    async def test_a_failed_player_list_is_none(self):
        town = self.make_town()
        self.client.replies["select * from players"] = BAD_QUERY
        with self.assertLogs("bot.clients.query", "ERROR"):
            self.assertIsNone(await town.get_player("ana"))

    async def test_the_restart_lock_pauses_queries_but_not_the_login_check(self):
        town = self.make_town()
        async with town.channel_restart_lock:
            self.assertIsNone(await town.get_query("select * from dungeon"))
            self.assertIsNotNone(await town.get_query("select * from session", essential=True))
        self.assertEqual(self.client.calls, ["select * from session"])

    async def test_a_town_that_was_shut_down_is_paused(self):
        town = self.make_town()
        town.manager.town_shutdown.held.add(town)
        self.assertIsNone(await town.get_query("select * from village"))
        self.assertEqual(self.client.calls, [])

    async def test_one_row_tables_share_the_cache(self):
        town = self.make_town()
        self.client.replies["select * from tower"] = [{"floor": 3}]
        self.assertEqual(await town.get_tower(), {"floor": 3})
        self.assertEqual(await town.get_one_row("tower"), {"floor": 3})
        self.assertEqual(len(self.client.calls), 1)


class RealServer(AsyncTestCase):
    async def asyncSetUp(self):
        self.addAsyncCleanup(close_session)

    async def test_the_games_timeout_counts_as_unanswered(self):
        reply = "Failed to parse the following query: 'select * from session', exception: System.TimeoutException: The game did not answer the query in time."
        sent = []

        async def handler(request):
            sent.append(request.path)
            return web.json_response(reply)

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        q = TownQuery(QueryClient(str(server.make_url(""))), "town")
        with self.assertLogs("bot.clients", "WARNING"):
            self.assertIsNone(await q.get("select * from session"))
        self.assertTrue(q.holding())
        self.assertIsNone(await q.get("select * from village"))
        self.assertEqual(len(sent), 1)

    async def test_requests_wait_longer_than_the_game(self):
        self.assertGreater(townquery.REQUEST_TIMEOUT, 5)
        client = FakeClient()
        timeouts = []
        request = client.request

        async def record(query, timeout):
            timeouts.append(timeout)
            return await request(query, timeout)

        client.request = record
        await TownQuery(client).get("select * from session")
        self.assertEqual(timeouts, [townquery.REQUEST_TIMEOUT])


if __name__ == "__main__":
    unittest.main()
