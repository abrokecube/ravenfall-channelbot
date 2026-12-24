"""`!stock <item>`, `!stock all` (the site's item page) and `!stock all --paste`."""

import unittest
from types import SimpleNamespace
from unittest import mock

from urllib.parse import parse_qs, urlsplit

from bot.cogs import redeem_rf
from bot.cogs.redeem_rf import RedeemRFCog, stock_site_url
from bot.commands.dispatchers import CommandDispatcher, TwitchRedeemDispatcher
from bot.commands.enums import EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import TwitchMessageEvent
from bot.commands.exceptions import UnknownArgumentError
from bot.commands.global_context import GlobalContext
from bot.viewerlookup import check_viewer_key, key_secret
from tests.async_case import AsyncTestCase
from tests.test_channel_bugfixes import set_env

PASTE_URL = "https://bin.example/abc"


class StockSiteUrl(unittest.TestCase):
    def test_link(self):
        self.assertEqual(
            stock_site_url("https://rf.example", "TownOne", "Viewer_1"),
            "https://rf.example/items?town=townone&u=viewer_1",
        )

    def test_no_login(self):
        self.assertEqual(stock_site_url("https://rf.example", "town"), "https://rf.example/items?town=town")

    def test_no_site(self):
        self.assertIsNone(stock_site_url("", "town", "viewer"))


class StockCommands(AsyncTestCase):
    async def asyncSetUp(self):
        set_env(self, SITE_PUBLIC_URL="https://rf.example", SITE_PUSH_TOKEN="token")
        patcher = mock.patch.object(redeem_rf.sitepush, "enabled", return_value=True)
        self.push_enabled = patcher.start()
        self.addCleanup(patcher.stop)
        self.g_ctx = GlobalContext()
        self.event_manager = EventManager(self.g_ctx)
        self.dispatcher = CommandDispatcher()
        self.event_manager.add_dispatcher(self.dispatcher)
        self.event_manager.add_dispatcher(TwitchRedeemDispatcher())
        self.channel = SimpleNamespace(channel_name="Town1", channel_id="2002")
        self.g_ctx.ravenfall_manager = SimpleNamespace(
            get_channel=lambda channel_name=None, channel_id=None: (
                self.channel if (channel_name or "").lower() == "town1" else None
            ),
        )

        async def noop_setup(_self):
            return None

        with mock.patch.object(RedeemRFCog, "setup", noop_setup):
            await self.event_manager.add_cog(RedeemRFCog)
        cog = self.event_manager.cogs["RedeemRFCog"]
        cog.idle_points.cancel()
        cog.item_price_dict = {"iron ore": 7}

        self.counts = {"Iron Ore": 12}
        self.uncounted = False
        self.uploaded: list[str] = []

        async def upload(text):
            self.uploaded.append(text)
            return PASTE_URL

        for name, value in (
            ("get_all_item_count", mock.AsyncMock(side_effect=lambda _ch: (dict(self.counts), self.uncounted))),
            ("get_item_count", mock.AsyncMock(side_effect=lambda *_: (None, 3, self.uncounted))),
            ("get_coins_count", mock.AsyncMock(side_effect=lambda _ch: (0, self.uncounted))),
            ("upload_to_bin", upload),
        ):
            patcher = mock.patch.object(redeem_rf, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def dispatch(self, text: str) -> mock.AsyncMock:
        event = TwitchMessageEvent(
            platform=EventSource.Twitch,
            data=mock.Mock(),
            text=text,
            id="msg-1",
            author_login="Viewer",
            author_name="Viewer",
            author_id="1001",
            author_roles={UserRole.USER},
            room_name="town1",
            room_id="2002",
            bot_user_login="bot",
            bot_user_name="bot",
            bot_user_id="3003",
            bot_twitch=mock.Mock(),
            channel_twitch=None,
            twitch_chat=mock.AsyncMock(),
        )
        reply = mock.AsyncMock()
        event.reply = reply  # type: ignore[method-assign]
        await self.dispatcher.dispatch(self.g_ctx, event, respond_to_errors=False)
        return reply

    async def test_paste_flag_forms(self):
        for text in ("!stock all paste=yes", "!stock all --text"):
            reply = await self.dispatch(text)
            reply.assert_awaited_once_with(f"Stock list: {PASTE_URL}")
        self.assertEqual(len(self.uploaded), 2)

    async def test_stock_all_paste_uploads_the_list(self):
        reply = await self.dispatch("!stock all --paste")
        reply.assert_awaited_once_with(f"Stock list: {PASTE_URL}")
        self.assertEqual(len(self.uploaded), 1)
        lines = self.uploaded[0].split("\n")
        self.assertEqual(lines[0], "Stock list for channel: Town1")
        self.assertEqual(lines[2], f"  {'Item'.ljust(27)} {'Stock'.rjust(6)}  {'Price'.rjust(7)}")
        self.assertIn("Raw Materials --- -- -- - -", lines)
        iron = next(line for line in lines if line.startswith("  Iron Ore"))
        self.assertEqual(iron, "  Iron Ore ...................... 12 ...... 7")

    async def test_stock_item_reply(self):
        reply = await self.dispatch("!stock iron ore")
        reply.assert_awaited_once_with("There are currently 3× Iron Ore(s) in stock.")
        self.assertEqual(self.uploaded, [])

    async def test_says_when_not_all_of_it_is_counted(self):
        for text, counted in (("!stock iron ore", "3× Iron Ore(s) in stock"), ("!stock coins", "0 coins in stock")):
            for self.uncounted, note in (False, "."), (True, " (not all counted yet)."):
                self.assertTrue((await self.dispatch(text)).await_args.args[0].endswith(counted + note))
        await self.dispatch("!stock all --paste")
        self.assertEqual(self.uploaded[0].split("\n")[0], "Stock list for channel: Town1 (not all counted yet)")

    async def test_stock_all_links_the_page_with_the_askers_key(self):
        reply = await self.dispatch("!stock all")
        reply.assert_awaited_once()
        url = urlsplit(reply.await_args.args[0].removeprefix("Items and stock: "))
        query = parse_qs(url.query)
        self.assertEqual((url.netloc, url.path), ("rf.example", "/items"))
        self.assertEqual((query["town"], query["u"]), (["town1"], ["viewer"]))
        self.assertTrue(check_viewer_key(key_secret("token"), "viewer", query["k"][0]))
        self.assertFalse(check_viewer_key(key_secret("token"), "someone", query["k"][0]))
        self.assertEqual(self.uploaded, [])

    async def test_stock_all_of_another_channel(self):
        reply = await self.dispatch("!stock all channel=town1")
        self.assertIn("/items?town=town1&", reply.await_args.args[0])

    async def test_stock_all_site_is_gone(self):
        with self.assertRaises(UnknownArgumentError):
            await self.dispatch("!stock all site")
        self.assertEqual(self.uploaded, [])

    async def test_stock_all_without_a_site_uploads_the_paste(self):
        set_env(self, SITE_PUBLIC_URL="", SITE_PUSH_TOKEN="token")
        reply = await self.dispatch("!stock all")
        reply.assert_awaited_once_with(f"Stock list: {PASTE_URL}")
        self.assertEqual(len(self.uploaded), 1)

    async def test_stock_all_without_the_push_channel_uploads_the_paste(self):
        self.push_enabled.return_value = False
        reply = await self.dispatch("!stock all")
        reply.assert_awaited_once_with(f"Stock list: {PASTE_URL}")
        self.assertEqual(len(self.uploaded), 1)


if __name__ == "__main__":
    unittest.main()
