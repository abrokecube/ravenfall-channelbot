"""Run with: python -m unittest tests.test_freeze_watch

Restarts over long loading freezes (bot/freezewatch.py): when they call for one,
`RFChannel.check_freezes`, the boss rush the bot ends with `!tower rush stop`
in chat while the restart waits, and the rushes it refuses meanwhile.
"""

import asyncio
import json
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from bot import freezewatch
from bot.clients.townquery import TownQuery
from bot.freezewatch import RushStops, long_freezes, typical_freeze
from bot.ravenfallrestarttask import RestartReason
from tests.async_case import AsyncTestCase
from tests.test_channel_bugfixes import make_town
from tests.test_event_info import make_town as make_event_town, system_message
from tests.test_town_query import Clock, FakeClient

UP = freezewatch.MIN_UPTIME_S + 60
RUSH_STARTED = (
    "Boss rush! {count} bosses from floor {fromfloor}, part {frompart} to floor {tofloor}, part {topart}, "
    "about {minutes} min. The group goes to each part in turn, and !tower takes you to the rush from anywhere."
)


class FakeTask:
    def __init__(self, reason, time_left=120.0, label=""):
        self.reason = reason
        self.time_left = time_left
        self.label = label
        self.done = False

    def finished(self):
        return self.done

    def get_time_left(self):
        return self.time_left


def freeze_town(freezes=(), threshold=25):
    """A town whose game froze for `freezes` seconds, a minute apart, and whose restarts are recorded."""
    town = make_town()
    town.restart_task = None
    town.freeze_restart_seconds = threshold
    town.rush_stops = RushStops()
    town.tower_rush_seen_at = None
    clock = Clock()
    town_query = TownQuery(FakeClient(), "town", clock=clock)
    for i, length in enumerate(freezes):
        town_query.freezes.append((clock.now - (len(freezes) - i) * 60, float(length)))
    town._game_query = town_query
    town.queued = []

    def queue_restart(time_to_restart=None, mute_countdown=False, label="", reason=None, **_kwargs):
        task = FakeTask(reason, time_to_restart, label)
        town.restart_task = task
        town.queued.append(task)
        return task

    town.queue_restart = queue_restart
    return town


def chat(town):
    return [c.args[0] for c in town.send_chat_message.await_args_list]


class TypicalFreeze(unittest.TestCase):
    def test_the_median_of_the_last_few(self):
        self.assertEqual(typical_freeze([90, 10, 12, 40, 11, 13]), 12)
        self.assertEqual(typical_freeze([20, 20, 120, 20, 20]), 20)
        self.assertIsNone(typical_freeze([30, 30, 30, 30]))

    def test_long_freezes_reach_the_threshold(self):
        self.assertEqual(long_freezes([25, 26, 30, 24, 27], 25), 26)
        self.assertIsNone(long_freezes([25, 22, 30, 24, 23], 25))
        self.assertIsNone(long_freezes([60] * 5, 0))


class RushStopTries(unittest.TestCase):
    def test_a_minute_between_tries_and_three_at_most(self):
        stops = RushStops()
        self.assertTrue(stops.due(0))
        stops.sent(0)
        self.assertFalse(stops.due(30))
        for now in (60, 120):
            self.assertTrue(stops.due(now))
            stops.sent(now)
        self.assertFalse(stops.due(200))
        self.assertFalse(stops.used_up(150))
        self.assertTrue(stops.used_up(180))
        self.assertFalse(stops.used_up(240))  # reported once

    def test_a_new_rush_gets_its_own_tries(self):
        stops = RushStops()
        for now in (0, 60, 120):
            stops.sent(now)
        stops.new_rush()
        self.assertTrue(stops.due(130))
        self.assertTrue(stops.explained)

    def test_a_vote_is_not_sent_again(self):
        stops = RushStops()
        stops.sent(0)
        stops.refused = True
        self.assertFalse(stops.due(100))
        self.assertFalse(stops.used_up(1000))


class CheckFreezes(AsyncTestCase):
    async def test_long_freezes_restart_the_game(self):
        town = freeze_town([24, 30, 26, 28, 31])
        with self.assertLogs("bot.ravenfallchannel", "WARNING"):
            await town.check_freezes(UP)
        task = town.restart_task
        self.assertEqual(task.reason, RestartReason.LONG_FREEZES)
        self.assertEqual(task.time_left, 120)
        self.assertIn("28 s", task.label)
        self.assertTrue(town.freeze_restart_pending())
        self.assertEqual(chat(town), [])  # no boss rush to end

        await town.check_freezes(UP)
        self.assertEqual(len(town.queued), 1)

    def assert_no_restart(self, town):
        self.assertEqual(town.queued, [])

    async def test_not_before_three_hours_and_ten_minutes(self):
        town = freeze_town([40] * 5)
        await town.check_freezes(freezewatch.MIN_UPTIME_S - 1)
        self.assert_no_restart(town)

    async def test_short_freezes_and_one_long_one(self):
        town = freeze_town([12, 14, 124, 13, 15])
        await town.check_freezes(UP)
        self.assert_no_restart(town)

    async def test_too_few_freezes(self):
        town = freeze_town([40] * 4)
        await town.check_freezes(UP)
        self.assert_no_restart(town)

    async def test_old_freezes_do_not_count(self):
        town = freeze_town([40] * 5)
        town._game_query._clock.now += freezewatch.FREEZE_WINDOW_S
        await town.check_freezes(UP)
        self.assert_no_restart(town)

    async def test_turned_off(self):
        town = freeze_town([40] * 5, threshold=0)
        await town.check_freezes(UP)
        self.assert_no_restart(town)

    async def test_a_town_without_queries_yet(self):
        town = freeze_town()
        del town._game_query
        await town.check_freezes(UP)
        self.assert_no_restart(town)

    async def test_it_takes_over_a_scheduled_restart_that_is_far_off(self):
        town = freeze_town([40] * 5)
        town.restart_task = FakeTask(RestartReason.AUTO, time_left=3600)
        with self.assertLogs("bot.ravenfallchannel", "WARNING"):
            await town.check_freezes(UP)
        self.assertEqual(town.restart_task.reason, RestartReason.LONG_FREEZES)

    async def test_it_leaves_other_restarts_alone(self):
        for task in (
            FakeTask(RestartReason.AUTO, time_left=60),
            FakeTask(RestartReason.USER, time_left=3600),
            FakeTask(RestartReason.GAME_UPDATE, time_left=3600),
        ):
            with self.subTest(reason=task.reason, time_left=task.time_left):
                town = freeze_town([40] * 5)
                town.restart_task = task
                await town.check_freezes(UP)
                self.assert_no_restart(town)

    async def test_a_finished_restart_does_not_count(self):
        town = freeze_town([40] * 5)
        town.restart_task = FakeTask(RestartReason.USER)
        town.restart_task.done = True
        with self.assertLogs("bot.ravenfallchannel", "WARNING"):
            await town.check_freezes(UP)
        self.assertEqual(town.restart_task.reason, RestartReason.LONG_FREEZES)

    async def test_a_restart_that_was_not_queued(self):
        town = freeze_town([40] * 5)
        town.queue_restart = mock.Mock(return_value=None)  # held for an update
        town.tower_rush_seen_at = time.monotonic()
        await town.check_freezes(UP)
        self.assertEqual(chat(town), [])


class EndingTheRush(AsyncTestCase):
    async def queue(self, town):
        town.tower_rush_seen_at = time.monotonic()
        with self.assertLogs("bot.ravenfallchannel", "WARNING"):
            await town.check_freezes(UP)

    async def test_the_bot_says_why_and_stops_the_rush_in_chat(self):
        town = freeze_town([30] * 5)
        await self.queue(town)
        self.assertEqual(chat(town), [
            "Ravenfall's loading freezes have gotten long (30 s), so it restarts soon. Ending the boss rush.",
            "!tower rush stop",
        ])

    async def test_it_tries_again_while_the_rush_runs(self):
        town = freeze_town([30] * 5)
        await self.queue(town)
        await town.check_freezes(UP)  # too soon
        self.assertEqual(len(chat(town)), 2)
        for _ in range(2):
            town.rush_stops.last_at -= freezewatch.RUSH_STOP_RETRY_S
            await town.check_freezes(UP)
        self.assertEqual(chat(town)[1:], ["!tower rush stop"] * 3)

        town.rush_stops.last_at -= freezewatch.RUSH_STOP_RETRY_S
        with self.assertLogs("bot.ravenfallchannel", "ERROR"):
            await town.check_freezes(UP)
        self.assertEqual(len(chat(town)), 4)

    async def test_nothing_more_once_the_rush_is_over(self):
        town = freeze_town([30] * 5)
        await self.queue(town)
        town.tower_rush_seen_at = None
        town.rush_stops.last_at -= freezewatch.RUSH_STOP_RETRY_S
        await town.check_freezes(UP)
        self.assertEqual(len(chat(town)), 2)

    async def test_a_stop_taken_for_a_vote_is_not_said_again(self):
        town = freeze_town([30] * 5)
        await self.queue(town)
        settings = SimpleNamespace(bot_user_id="99")
        with mock.patch("bot.ravenfallchannel.get_settings", return_value=settings):
            town.note_rush_stop_vote({"Recipent": {"PlatformId": "5"}})
            self.assertFalse(town.rush_stops.refused)
            with self.assertLogs("bot.ravenfallchannel", "ERROR"):
                town.note_rush_stop_vote({"Recipent": {"PlatformId": "99"}})
        self.assertTrue(town.rush_stops.refused)
        town.rush_stops.last_at -= freezewatch.RUSH_STOP_RETRY_S
        await town.check_freezes(UP)
        self.assertEqual(len(chat(town)), 2)

    async def test_a_rush_that_starts_anyway_is_stopped(self):
        town = make_event_town()
        town.ravenbot_prefixes = ("!",)
        town.restart_task = FakeTask(RestartReason.LONG_FREEZES)
        town.rush_stops = RushStops(freeze_s=30)
        for now in (0, 60, 120):
            town.rush_stops.sent(time.monotonic() - 200 + now)
        await town.process_ravenfall_message(system_message(RUSH_STARTED, "4", "2", "1", "3", "10", "12"), None)
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual([c.args[0] for c in town.send_chat_message.await_args_list], ["!tower rush stop"])

    async def test_no_rush_is_stopped_without_a_pending_restart(self):
        town = make_event_town()
        town.restart_task = None
        await town.process_ravenfall_message(system_message(RUSH_STARTED, "4", "2", "1", "3", "10", "12"), None)
        for _ in range(5):
            await asyncio.sleep(0)
        town.send_chat_message.assert_not_awaited()


class RefusingRushes(AsyncTestCase):
    def tower_command(self, arguments):
        return {
            "Identifier": "tower_command",
            "Content": json.dumps(arguments),
            "Sender": {"Username": "ana"},
            "CorrelationId": "c1",
        }

    async def refuses(self, town, arguments):
        refused = town.refuses_tower_rush(self.tower_command(arguments))
        await asyncio.sleep(0)
        return refused

    async def test_rushes_are_refused_while_the_restart_waits(self):
        town = freeze_town()
        town.tower = {"step": 30, "allcleared": False}
        self.assertFalse(await self.refuses(town, "rush 2"))
        town.restart_task = FakeTask(RestartReason.LONG_FREEZES)
        for arguments in ("rush 2", "rush", "vote rush 3-1 4-10", "bossrush all"):
            with self.subTest(arguments=arguments), self.assertLogs("bot.ravenfallchannel", "INFO"):
                self.assertTrue(await self.refuses(town, arguments))
        self.assertEqual(
            town.send_chat_message.await_args.args[0],
            "Boss rushes are off until Ravenfall restarts: its loading freezes have gotten long.",
        )
        self.assertEqual(town.send_chat_message.await_args.kwargs["reply_id"], "c1")
        for arguments in ("rush stop", "rush info", "", "part 7"):
            with self.subTest(arguments=arguments):
                self.assertFalse(await self.refuses(town, arguments))

    async def test_floor_one_is_still_refused_on_its_own(self):
        town = freeze_town()
        town.tower = {"step": 30, "allcleared": False}
        with self.assertLogs("bot.ravenfallchannel", "INFO") as logs:
            self.assertTrue(await self.refuses(town, "rush 1"))
        self.assertIn("a boss rush from floor 1", logs.output[0])
        self.assertIn("floor 1 are turned off", town.send_chat_message.await_args.args[0])

    async def test_once_the_restart_is_over_rushes_are_back(self):
        town = freeze_town()
        town.tower = {"step": 30, "allcleared": False}
        town.restart_task = FakeTask(RestartReason.LONG_FREEZES)
        town.restart_task.done = True
        self.assertFalse(await self.refuses(town, "rush 2"))


if __name__ == "__main__":
    unittest.main()
