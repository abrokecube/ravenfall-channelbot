"""Stopping a box's processes: closing their windows first, and killing what doesn't close.

Run with: python -m unittest tests.test_stop_process
"""

from unittest import mock

from bot import ravenfallchannel
from tests.async_case import AsyncTestCase
from tests.fastclock import FastTime, speed_up_time
from tests.test_channel_bugfixes import set_env
from tests.test_ravenfall_updater import FakeManager, make_town
from utils import runshell


class FakeProcess:
    def __init__(self, test: "StopProcess", pid: int, name: str, closes_after: float | None, dies: bool = True):
        self.test = test
        self.pid = pid
        self._name = name
        self.closes_after = closes_after
        self.dies = dies
        self.asked_at: float | None = None
        self.killed = False

    def name(self):
        return self._name

    def is_running(self):
        if self.killed and self.dies:
            return False
        if self.asked_at is None or self.closes_after is None:
            return True
        return self.test.clock.monotonic() - self.asked_at < self.closes_after

    def kill(self):
        self.killed = True


class StopProcess(AsyncTestCase):
    def setUp(self):
        set_env(self, SANDBOXIE_START_PATH="C:/Sandboxie/Start.exe")
        speed_up_time(self)
        self.clock = FastTime(20)
        self.processes: dict[int, FakeProcess] = {}
        self.windowless: set[int] = set()
        self.asked: list[int] = []
        self.commands: list[str] = []
        self.list_code = 0

        async def run(command):
            self.commands.append(command)
            if "/listpids" in command:
                return self.list_code, "\r\n".join(map(str, (len(self.processes), *self.processes)))
            return 0, ""

        def ask_to_close(hwnd):
            pid = hwnd - 1000
            self.asked.append(pid)
            self.processes[pid].asked_at = self.clock.monotonic()
            return True

        for target, name, replacement in (
            (runshell, "time", self.clock),
            (runshell, "runshell", run),
            (runshell.psutil, "Process", lambda pid: self.processes[pid]),
            (runshell.windows, "main_window", lambda pid: None if pid in self.windowless else pid + 1000),
            (runshell.windows, "ask_to_close", ask_to_close),
        ):
            patcher = mock.patch.object(target, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def add(self, pid: int, name: str = "Ravenfall.exe", closes_after: float | None = None, dies: bool = True):
        self.processes[pid] = process = FakeProcess(self, pid, name, closes_after, dies)
        return process

    def taskkills(self) -> list[str]:
        return [command for command in self.commands if "taskkill /f" in command]

    async def stop(self, close_timeout: float = 30) -> float:
        started = self.clock.monotonic()
        await runshell.stop_process("box", "Ravenfall.exe", close_timeout)
        return self.clock.monotonic() - started

    async def test_a_game_that_closes_itself_is_not_killed(self):
        game = self.add(12, closes_after=4)
        took = await self.stop()
        self.assertFalse(game.killed)
        self.assertEqual(self.asked, [12])
        self.assertEqual(self.taskkills(), [])
        self.assertLess(took, 25)

    async def test_a_game_that_does_not_close_is_asked_once_and_killed_at_the_timeout(self):
        game = self.add(12)
        took = await self.stop()
        self.assertTrue(game.killed)
        self.assertEqual(self.asked, [12])
        self.assertEqual(self.taskkills(), [])
        self.assertGreaterEqual(took, 30)

    async def test_a_game_without_a_window_is_killed_at_once(self):
        game = self.add(12)
        self.windowless.add(12)
        took = await self.stop()
        self.assertTrue(game.killed)
        self.assertEqual(self.asked, [])
        self.assertLess(took, 25)

    async def test_other_processes_are_left_alone(self):
        self.add(12, closes_after=1)
        bot = self.add(16, "RavenBot.exe")
        await self.stop()
        self.assertEqual(self.asked, [12])
        self.assertFalse(bot.killed)

    async def test_the_count_in_the_listing_is_not_a_process(self):
        self.add(12, closes_after=1)
        # Another box's game whose id happens to be the number of processes
        stranger = FakeProcess(self, 1, "Ravenfall.exe", None)
        with mock.patch.object(runshell.psutil, "Process", lambda pid: {**self.processes, 1: stranger}[pid]):
            await self.stop()
        self.assertEqual(self.asked, [12])
        self.assertFalse(stranger.killed)

    async def test_a_failed_listing_falls_back_to_taskkill(self):
        self.add(12)
        self.list_code = 1
        await self.stop()
        self.assertEqual(self.asked, [])
        self.assertEqual(len(self.taskkills()), 1)

    async def test_a_process_that_survives_the_kill_gets_taskkill(self):
        self.add(12, dies=False)
        await self.stop()
        self.assertEqual(len(self.taskkills()), 1)

    async def test_without_a_timeout_it_is_killed_as_before(self):
        self.add(12, closes_after=1)
        await self.stop(0)
        self.assertEqual(self.asked, [])
        self.assertEqual(len(self.taskkills()), 1)
        self.assertEqual(len(self.commands), 1)


class GameStops(AsyncTestCase):
    """Every way of stopping the game gives it time to close."""

    async def asyncSetUp(self):
        speed_up_time(self)
        self.stop = mock.AsyncMock()
        self.restart = mock.AsyncMock(return_value=(1, ""))  # gives up right after the restart
        for name, replacement in (
            ("stop_process", self.stop),
            ("start_process", mock.AsyncMock(return_value=(1, ""))),
            ("restart_process", self.restart),
            ("list_box_processes", mock.AsyncMock(return_value=None)),
        ):
            patcher = mock.patch.object(ravenfallchannel, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.town = make_town(FakeManager(), "a", "1", [])

    async def test_shutdown(self):
        await self.town._stop_ravenfall()
        self.stop.assert_awaited_once_with("a", "Ravenfall.exe", close_timeout=30)

    async def test_update(self):
        await self.town._restart_ravenfall(run_pre_restart=False, before_start=mock.AsyncMock())
        self.stop.assert_awaited_once_with("a", "Ravenfall.exe", close_timeout=30)
        self.restart.assert_not_awaited()

    async def test_restart(self):
        await self.town._restart_ravenfall(run_pre_restart=False)
        self.restart.assert_awaited_once()
        self.assertEqual(self.restart.call_args.kwargs, {"close_timeout": 30})

    async def test_ravenbot_is_still_killed_at_once(self):
        await self.town.stop_ravenbot()
        self.stop.assert_awaited_once_with("a", "RavenBot.exe")
