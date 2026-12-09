"""Run with: python -m unittest tests.test_game_logs"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.async_case import AsyncTestCase
from bot.cogs import game
from bot.cogs.game import GameCog
from bot.gamelogs import read_log, town_log_folder
from tests.test_channel_bugfixes import set_env

GAME_DATA = Path("AppData", "LocalLow", "Shinobytes", "Ravenfall Legacy")


class LogFolder(unittest.TestCase):
    def test_found_from_the_sandboxed_game_folder(self):
        folder = town_log_folder(
            "box_02",
            log_folder=None,
            sandboxed_folder=r"C:\Sandbox\me\{box}\user\current\stuff\Ravenfall",
        )
        self.assertEqual(folder, Path(r"C:\Sandbox\me\box_02\user\current") / GAME_DATA)

    def test_log_folder_setting_wins(self):
        folder = town_log_folder(
            "box_03",
            log_folder=r"D:\logs\{box}",
            sandboxed_folder=r"C:\Sandbox\me\{box}\user\current\stuff\Ravenfall",
        )
        self.assertEqual(folder, Path(r"D:\logs\box_03"))

    def test_none_without_a_box_or_a_user_profile(self):
        self.assertIsNone(town_log_folder("", log_folder=r"D:\logs", sandboxed_folder=None))
        self.assertIsNone(town_log_folder("box_02", log_folder=None, sandboxed_folder=None))
        self.assertIsNone(town_log_folder("box_02", log_folder=None, sandboxed_folder=r"C:\Games\{box}\Ravenfall"))


class ReadLog(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name, "ravenfall.log")

    def test_log_is_read_whole(self):
        self.path.write_bytes(b"one\ntwo\n")
        log = read_log(self.path)
        self.assertEqual(log.text, "one\ntwo\n")
        self.assertEqual(log.size, 8)

    def test_bad_bytes_are_replaced(self):
        self.path.write_bytes(b"ok \xff\n")
        self.assertEqual(read_log(self.path).text, "ok \ufffd\n")


class RfLogsCommand(AsyncTestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.logs = Path(self.folder.name, "box_02")
        self.logs.mkdir()
        set_env(self, RAVENFALL_SANDBOXED_LOG_FOLDER=str(Path(self.folder.name, "{box}")))
        self.cog = GameCog.__new__(GameCog)
        self.ctx = SimpleNamespace(message=SimpleNamespace(reply=mock.AsyncMock()))
        self.town = SimpleNamespace(channel_name="town", sandboxie_box="box_02")
        self.upload = mock.AsyncMock(side_effect=lambda text, **kwargs: f"https://paste/{kwargs['title']}")
        patcher = mock.patch.object(game, "upload_to_bin", self.upload)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_uploads_both_logs_and_replies_with_the_links(self):
        (self.logs / "ravenfall.log").write_bytes(b"game log\n")
        (self.logs / "Player.log").write_bytes(b"unity log\n")
        await self.cog.rflogs(self.ctx, channel=self.town)
        self.ctx.message.reply.assert_awaited_once_with(
            "ravenfall.log: https://paste/ravenfall.log • town • Player.log: https://paste/Player.log • town"
        )
        # The two logs are read and uploaded concurrently, so match them by title, not order.
        texts = {call.kwargs["title"]: call.args[0] for call in self.upload.await_args_list}
        self.assertTrue(texts["ravenfall.log • town"].startswith("ravenfall.log • town • last written "))
        self.assertTrue(texts["ravenfall.log • town"].endswith("\n\ngame log\n"))
        self.assertTrue(texts["Player.log • town"].endswith("\n\nunity log\n"))

    async def test_prev_uploads_the_last_sessions_logs_and_says_which_are_missing(self):
        (self.logs / "ravenfall-prev.log").write_bytes(b"old\n")
        await self.cog.rflogs(self.ctx, channel=self.town, prev=True)
        self.ctx.message.reply.assert_awaited_once_with(
            "ravenfall-prev.log: https://paste/ravenfall-prev.log • town • Player-prev.log: not found"
        )

    async def test_says_when_the_folder_cant_be_found(self):
        self.town.sandboxie_box = ""
        await self.cog.rflogs(self.ctx, channel=self.town)
        self.assertIn("Can't find town's log folder", self.ctx.message.reply.await_args.args[0])
        self.upload.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
