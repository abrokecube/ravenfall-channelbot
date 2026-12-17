"""Towns whose game or RavenBot isn't running, as after a reboot: started at once.

Run with: python -m unittest tests.test_cold_start
"""

import asyncio
import time
from unittest import mock

from bot.models import RFChannelEvent
from bot.ravenfallrestarttask import RestartReason
from tests.async_case import AsyncTestCase
from tests.fastclock import speed_up_time
from tests.test_channel_bugfixes import set_env
from tests.test_ravenfall_updater import FakeManager, make_town
from utils import runshell


class ColdStartTestCase(AsyncTestCase):
    async def asyncSetUp(self):
        speed_up_time(self)
        self.log: list[str] = []
        # The processes running in each box; None if they can't be listed
        self.boxes: dict[str, set[str] | None] = {}
        self.manager = FakeManager()

        async def list_box_processes(box):
            processes = self.boxes.get(box)
            return None if processes is None else set(processes)

        async def stop_process(box, process, close_timeout=0):
            self.log.append(f"stop {box} {process}")
            if self.boxes.get(box) is not None:
                self.boxes[box].discard(process.lower())

        async def start_process(box, command):
            process = "ravenbot.exe" if "RavenBot" in command else "ravenfall.exe"
            self.log.append(f"start {box} {process}")
            if self.boxes.get(box) is not None:
                self.boxes[box].add(process)
            return 0, ""

        async def restart_process(box, process, command, close_timeout=0):
            await stop_process(box, process)
            return await start_process(box, command)

        for target, replacement in (
            ("bot.ravenfallchannel.list_box_processes", list_box_processes),
            ("bot.ravenfallchannel.stop_process", stop_process),
            ("bot.ravenfallchannel.start_process", start_process),
            ("bot.ravenfallchannel.restart_process", restart_process),
        ):
            patcher = mock.patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def town(self, name: str, processes: set[str] | None):
        """A town whose game answers queries only while its process runs."""
        self.boxes[name] = processes
        town = make_town(self.manager, name, "1", self.log)
        town.checked_ravenbot = False
        town.last_game_answer = time.time()
        town.auto_restart = False

        async def get_query(*_args, **_kwargs):
            if "ravenfall.exe" not in (self.boxes[name] or ()):
                return None
            return {"authenticated": True, "players": 1, "gameversion": "1", "secondssincestart": 10}

        town.get_query = get_query
        return town

    async def finish(self, town):
        await asyncio.wait_for(town.restart_task.wait(), 30)


class GameNotRunning(ColdStartTestCase):
    async def test_a_town_that_is_not_running_starts_on_the_first_check(self):
        town = self.town("a", set())
        await town.auto_restart_routine()

        self.assertEqual(town.restart_task.reason, RestartReason.NOT_RUNNING)
        await self.finish(town)
        # Started without stopping anything, then RavenBot, and no pre-restart
        self.assertEqual(self.log, ["start a ravenfall.exe", "start a ravenbot.exe", "post a"])

    async def test_a_running_game_that_does_not_answer_still_gets_its_two_minutes(self):
        town = self.town("a", {"ravenfall.exe", "ravenbot.exe"})
        town.get_query = mock.AsyncMock(return_value=None)
        await town.auto_restart_routine()
        self.assertIsNone(town.restart_task)

    async def test_a_box_that_cannot_be_listed_is_not_taken_for_empty(self):
        town = self.town("a", None)
        await town.auto_restart_routine()
        self.assertIsNone(town.restart_task)

    async def test_a_second_check_does_not_queue_it_again(self):
        town = self.town("a", set())
        await town.auto_restart_routine()
        task = town.restart_task
        town.queue_restart(2, label="Ravenfall isn't running", reason=RestartReason.NOT_RUNNING)
        self.assertIs(town.restart_task, task)
        await self.finish(town)

    async def test_it_does_not_wait_for_events_left_from_before_the_crash(self):
        town = self.town("a", set())
        peer = self.town("b", {"ravenfall.exe", "ravenbot.exe"})
        town.event = RFChannelEvent.DUNGEON
        town.dungeon = {"players": 3}
        await town.auto_restart_routine()
        town.restart_task.peers = [mock.Mock(own_event="dungeon")]
        await self.finish(town)
        self.assertIn("start a ravenfall.exe", self.log)
        self.assertIsNone(peer.restart_task)

    async def test_it_waits_for_ravennest_only_for_a_while(self):
        self.manager.ravennest_is_online = False
        town = self.town("a", set())
        await town.auto_restart_routine()
        await asyncio.sleep(10)
        self.assertTrue(town.restart_task.paused())
        await self.finish(town)
        self.assertIn("start a ravenfall.exe", self.log)

    async def test_restarting_a_town_that_is_not_running_stops_nothing(self):
        town = self.town("a", {"ravenbot.exe"})
        town.queue_restart(2, label="User restart", reason=RestartReason.USER)
        await self.finish(town)
        self.assertFalse([entry for entry in self.log if entry.startswith("stop")])
        self.assertIn("start a ravenfall.exe", self.log)


class RavenBotNotRunning(ColdStartTestCase):
    async def test_ravenbot_is_started_once_after_the_bot_starts(self):
        town = self.town("a", {"ravenfall.exe"})
        await town.auto_restart_routine()
        self.boxes["a"].discard("ravenbot.exe")
        await town.auto_restart_routine()
        self.assertEqual(self.log, ["start a ravenbot.exe"])

    async def test_a_running_ravenbot_is_left_alone(self):
        town = self.town("a", {"ravenfall.exe", "ravenbot.exe"})
        town.queue_restart(2, label="User restart", reason=RestartReason.USER)
        await self.finish(town)
        self.assertNotIn("start a ravenbot.exe", self.log)
        self.assertIn("stop a Ravenfall.exe", self.log)

    async def test_towns_sharing_a_box_start_one_ravenbot(self):
        a = self.town("box", {"ravenfall.exe"})
        b = make_town(self.manager, "b", "1", self.log)
        b.sandboxie_box = "box"
        b.checked_ravenbot = False
        b.get_query = a.get_query
        await asyncio.gather(a.start_ravenbot_if_down(), b.start_ravenbot_if_down())
        self.assertEqual(self.log, ["start box ravenbot.exe"])


class ListBoxProcesses(AsyncTestCase):
    def setUp(self):
        set_env(self, SANDBOXIE_START_PATH="C:/Sandboxie/Start.exe")

    async def list(self, code: int, output: str | None, names: dict[int, str] | None = None):
        names = names or {}

        def process(pid):
            if pid not in names:
                raise runshell.psutil.NoSuchProcess(pid)
            return mock.Mock(**{"name.return_value": names[pid]})

        with (
            mock.patch.object(runshell, "runshell", mock.AsyncMock(return_value=(code, output))) as run,
            mock.patch.object(runshell.psutil, "Process", side_effect=process),
        ):
            return await runshell.list_box_processes("box"), run

    async def test_names_its_processes_in_lowercase(self):
        processes, run = await self.list(0, "2\r\n12\r\n34\r\n", {12: "Ravenfall.exe", 34: "RavenBot.exe"})
        self.assertEqual(processes, {"ravenfall.exe", "ravenbot.exe"})
        self.assertIn("/box:box", run.call_args.args[0])
        self.assertIn("/listpids", run.call_args.args[0])

    async def test_an_empty_box_has_no_processes(self):
        for output in (None, "", "0\r\n"):
            self.assertEqual((await self.list(0, output))[0], set())

    async def test_a_failed_listing_is_unknown(self):
        self.assertIsNone((await self.list(1, ""))[0])

    async def test_no_sandboxie_is_unknown(self):
        set_env(self, SANDBOXIE_START_PATH="")
        self.assertIsNone((await self.list(0, "12"))[0])
