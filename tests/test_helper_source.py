"""Where the bot reads the helpers from (bot/helpers/source.py): multichat's answers, the
registry's, and what gifts, the scroll queue and `!control` do when the stock isn't known."""

from __future__ import annotations

import sqlite3
import tempfile
from collections import deque
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import ravenpy
from bot import gifting, ravenfallchannel
from bot.cogs import exchange
from bot.cogs.control import get_helpers, get_owner_characters
from bot.config import ConfigError
from bot.gameio import OutOfItemsError
from bot.gifting import StockNotReadyError
from bot.helpers.registry import SCROLL_NAMES, HelperAccount, HelperCharacter, HelperItem, HelperRegistry, StockUnknown
from bot.helpers.source import ITEM_COUNT_MAX_AGE_S, MultichatSource, RegistrySource, ScrollCounts
from bot.models import QueuedScroll, RFChannelEvent, RFChannelSubEvent, ScrollType
from bot.ravenfallchannel import OutOfStockError, RFChannel
from bot.ravenfallmanager import RFChannelManager
from bot.stockfeed import fetch_stock
from scripts import helperdata
from tests.async_case import AsyncTestCase
from tests.fake_multichat import FakeMultichat, multichat_source, scroll_data
from tests.test_channel_bugfixes import make_town, set_env
from tests.test_helper_characters import _payload, make_item

NOW = 1_800_000_000.0
RAID = ravenpy.get_item("Raid Scroll")
SEEN = datetime(2026, 1, 1)


def item(amount: int, *, soulbound: bool = False, known=RAID) -> HelperItem:
    return HelperItem(known.id, known.name, amount, soulbound)


def helper(char_id="c1", twitch_id="10", login="alice", index=1, *, scrolls=5, coins=100, **fields) -> HelperCharacter:
    """A character in town "a" that has been read and is in the game."""
    fields = {"town_id": "a", "town_seen_at": SEEN, "in_game": True, "read_at": NOW, **fields}
    items = (item(scrolls),) if scrolls else ()
    return HelperCharacter(
        char_id=char_id, twitch_id=twitch_id, login=login, index=index, items=items, coins=coins, **fields,
    )


def unread(*args, **fields) -> HelperCharacter:
    return helper(*args, scrolls=0, coins=0, read_at=None, **fields)


def registry(*characters: HelperCharacter, loaded=True, round_done=True) -> HelperRegistry:
    """A registry that holds these, without a database."""
    made = HelperRegistry(mock.Mock(side_effect=AssertionError("no database here")), clock=lambda: NOW)
    made._characters = {c.char_id: c for c in characters}
    made._accounts = {c.twitch_id: HelperAccount(c.twitch_id, c.login) for c in characters}
    made.loaded = loaded
    made.last_round_at = NOW if round_done else None
    return made


def registry_source(*characters: HelperCharacter, **state) -> RegistrySource:
    return RegistrySource(registry(*characters, **state), lambda: {"a": "town a"})


def gift_town(source) -> SimpleNamespace:
    return SimpleNamespace(
        channel_id="a", channel_name="town a", sub_event=RFChannelSubEvent.NONE,
        manager=SimpleNamespace(helper_source=source), link=SimpleNamespace(hosted=False),
    )


class Multichat(AsyncTestCase):
    async def test_a_failed_read_is_unknown_not_empty(self):
        source = multichat_source()
        for read in (
            source.characters(), source.town_items("a"), source.town_coins("a"), source.town_stock("a"),
            source.scroll_counts("a"), source.character_item_counts(),
        ):
            with self.assertRaises(StockUnknown):
                await read
        with self.assertLogs("bot.helpers.source", "ERROR"):
            self.assertEqual((await source.town_desyncs(), await source.item_counts()), ({}, {}))

    async def test_incomplete_scroll_counts_are_unknown(self):
        with self.assertRaises(StockUnknown):
            await multichat_source(scrolls={}).scroll_counts("a")
        counts = await multichat_source(scrolls=scroll_data(raid=3)).scroll_counts("a")
        self.assertEqual((counts.in_town("Raid Scroll"), counts.in_town("Dungeon Scroll")), (3, 0))

    async def test_items_and_coins(self):
        source = multichat_source(
            items=[{"user_name": "alice", "char_index": 2, "items": [
                {"id": RAID.id, "amount": 5, "equipped": False, "soulbound": False},
                {"id": RAID.id, "amount": 9, "equipped": True, "soulbound": False},
                {"id": "not-an-item", "amount": 1, "equipped": False, "soulbound": False},
            ]}],
            coins=[{"user_name": "alice", "coins": 7}, {"user_name": "bob", "coins": -1}],
        )
        here = await source.town_items("a")
        self.assertEqual((here.item_counts, here.unread), ({"Raid Scroll": 5}, []))
        self.assertEqual([(c.login, c.index) for c in here.senders], [("alice", 2)])
        self.assertEqual((await source.town_coins("a")).coins, 7)

    async def test_uses_are_told_to_multichat_and_the_registry(self):
        known = registry(helper(), helper("c2", index=2, in_game=False))
        client = FakeMultichat()
        source = MultichatSource(known, client=client)
        # multichat's answer has no character id, only the account and number
        char = HelperCharacter(char_id="", twitch_id="10", login="alice", index=2)
        await source.track_item_use(char, RAID.id, 2)
        await source.track_coin_use(char, 30)
        client.track_item_use.assert_awaited_once_with("alice", 2, RAID.id, 2)
        client.track_coin_use.assert_awaited_once_with("alice", 30)
        self.assertEqual([(c.item_count, c.coins) for c in known.characters()], [(5, 70), (3, 70)])


class Registry(AsyncTestCase):
    async def test_unknown_until_the_accounts_are_loaded_and_read(self):
        for source in (registry_source(helper(), loaded=False), registry_source()):
            with self.assertRaises(StockUnknown):
                await source.characters()
        source = registry_source(helper(), round_done=False)
        self.assertEqual(len(await source.characters()), 1)  # who they are is known sooner
        for read in (source.town_items("a"), source.town_coins("a"), source.town_stock("a"), source.scroll_counts("a")):
            with self.assertRaises(StockUnknown):
                await read
        self.assertEqual(await source.item_counts(), {})

    async def test_a_town_without_helpers_has_nothing(self):
        source = registry_source(helper())
        here = await source.town_items("b")
        self.assertEqual((here.characters, here.item_counts), ((), {}))
        self.assertEqual((await source.scroll_counts("b")).in_town("Raid Scroll"), 0)

    async def test_an_account_sends_as_the_character_in_the_game(self):
        source = registry_source(
            helper("away", index=1, in_game=False),
            helper("here", index=2),
            helper("lost1", "20", "bob", 1, in_game=None),
            helper("lost2", "20", "bob", 2, in_game=None, town_seen_at=SEEN + timedelta(days=1)),
            helper("gone", "30", "carol", in_game=False),
            unread("new", "40", "dave"),
            helper("other", "50", "erin", town_id="b"),
        )
        here = await source.town_items("a")
        self.assertEqual({c.char_id for c in here.senders}, {"here", "lost2"})
        self.assertEqual({c.char_id for c in here.characters}, {"away", "here", "lost1", "lost2", "gone", "new"})
        self.assertEqual(here.item_counts, {"Raid Scroll": 25})
        self.assertEqual(here.unread, ["dave #1"])

    async def test_an_accounts_coins_count_once(self):
        source = registry_source(
            helper("c1", index=1, coins=100), helper("c2", index=2, coins=100, in_game=False),
            helper("c3", "20", "bob", coins=5), unread("c4", "20", "bob", index=2),
        )
        here = await source.town_coins("a")
        self.assertEqual((here.coins, here.unread), (105, []))
        self.assertEqual({c.char_id for c in here.senders}, {"c1", "c3"})
        self.assertEqual((await source.town_stock("a")).coins, 105)

    async def test_no_scrolls_is_only_known_when_everyone_was_read(self):
        source = registry_source(helper(scrolls=0), unread("c2", index=2), helper("c3", "20", "bob", town_id="b"))
        counts = await source.scroll_counts("a")
        with self.assertRaises(StockUnknown):
            counts.in_town("Raid Scroll")
        self.assertEqual(counts.anywhere("Raid Scroll"), 5)
        with self.assertRaises(StockUnknown):
            counts.anywhere("Dungeon Scroll")
        elsewhere = await source.scroll_counts("b")
        self.assertEqual((elsewhere.in_town("Raid Scroll"), elsewhere.in_town("Dungeon Scroll")), (5, 0))

    async def test_old_reads_give_no_desync_or_item_count(self):
        def at(age: float) -> RegistrySource:
            return registry_source(helper(desync_s=4.0, read_at=NOW - age), helper("c2", "20", "bob", desync_s=4.0, read_at=NOW - age))

        fresh = at(1)
        self.assertEqual((await fresh.town_desyncs(), await fresh.item_counts()), ({"a": 4.0}, {"a": 10}))
        self.assertEqual(await at(ITEM_COUNT_MAX_AGE_S + 1).item_counts(), {})
        self.assertEqual(await at(301).town_desyncs(), {})

    async def test_item_counts_by_character_leave_out_the_unread(self):
        source = registry_source(helper(), unread("c2", index=2), helper("c3", "20", "bob", town_id=None))
        self.assertEqual(
            [(c.char_id, c.login, c.town_name, c.count) for c in await source.character_item_counts()],
            [("c1", "alice", "town a", 5), ("c3", "bob", None, 5)],
        )

    async def test_uses_come_off_at_once(self):
        source = registry_source(helper(), helper("c2", index=2))
        await source.track_item_use(helper(), RAID.id, 4)
        await source.track_coin_use(helper(), 90)
        self.assertEqual((await source.scroll_counts("a")).in_town("Raid Scroll"), 6)
        self.assertEqual((await source.town_coins("a")).coins, 10)

    async def test_the_stock_page_and_its_unknown(self):
        self.assertEqual((await fetch_stock(gift_town(registry_source(helper()))))["coins"], 100)
        with self.assertLogs("bot.stockfeed", "INFO"):
            self.assertIsNone(await fetch_stock(gift_town(registry_source(helper(), round_done=False))))


class Gifts(AsyncTestCase):
    async def send_items(self, source, amount: int, to: str = "viewer"):
        """Runs `send_items` with a game that delivers all; who sent how many."""
        sent = []

        async def gift_once(_channel, giver, _recipient, _item, count, **_kwargs):
            sent.append((giver.char_id, count))
            return count

        with mock.patch.object(gifting, "gift_once", gift_once):
            await gifting.send_items(to, gift_town(source), "Raid Scroll", amount)
        return sent

    async def test_only_characters_in_the_game_send(self):
        source = registry_source(helper(scrolls=50, in_game=False), helper("c2", index=2, scrolls=3))
        self.assertEqual(await self.send_items(source, 3), [("c2", 3)])

    async def test_unknown_stock_is_not_out_of_stock(self):
        for name, source in {
            "not loaded": registry_source(helper(), loaded=False),
            "not all read": registry_source(helper(), unread("c2", "20", "bob")),
            "not in the game": registry_source(helper(scrolls=50, in_game=False)),
            "multichat down": multichat_source(),
        }.items():
            with self.subTest(name), self.assertRaises(StockNotReadyError):
                await self.send_items(source, 6)

    async def test_known_stock_can_be_out(self):
        with self.assertRaises(OutOfItemsError):
            await self.send_items(registry_source(helper()), 6)
        with self.assertRaises(OutOfItemsError):  # its own scrolls aren't sent to itself
            await self.send_items(registry_source(helper()), 1, to="Alice")

    async def test_soulbound_stock_is_never_sent(self):
        source = registry_source(replace(helper(), items=(item(9, soulbound=True), item(2))))
        self.assertEqual(await self.send_items(source, 2), [("c1", 2)])
        with self.assertRaises(OutOfItemsError):
            await self.send_items(source, 3)

    async def test_coins_come_once_from_each_account(self):
        source = registry_source(helper(coins=100), helper("c2", index=2, coins=100, in_game=False))
        with self.assertRaises(OutOfItemsError):
            await gifting.send_coins("viewer", gift_town(source), 150)
        with self.assertRaises(StockNotReadyError):
            await gifting.send_coins("viewer", gift_town(registry_source(helper(in_game=False))), 50)

    async def test_the_exchanges_stock_says_when_some_is_missing(self):
        town = gift_town(registry_source(helper(), unread("c2", "20", "bob"), helper("c3", "30", "carol", in_game=False)))
        stock = await exchange.get_sendable_stock(town)
        self.assertEqual((dict(stock), stock.unread, stock.may_reach(RAID.id, 999)), ({RAID.id: 5}, True, True))
        town.manager.helper_source = registry_source(helper(scrolls=7), helper("c2", "20", "bob", scrolls=40))
        after = await exchange.get_sendable_stock(town)
        self.assertFalse(after.unread)
        # Bob's 40 were only read now, so nobody sent them
        self.assertEqual(after.gained(RAID.id, stock), 2)

    async def test_the_exchanges_stock_may_be_on_someone_who_cannot_send_it_now(self):
        town = gift_town(registry_source(helper(), helper("c3", "30", "carol", scrolls=20, in_game=False)))
        stock = await exchange.get_sendable_stock(town)
        self.assertEqual((dict(stock), stock.unread), ({RAID.id: 5}, False))
        # Someone offline doesn't make a town that is really out look like one to try again later
        self.assertEqual([stock.may_reach(RAID.id, n) for n in (25, 26)], [True, False])
        self.assertFalse(stock.may_reach("other", 1))

    async def test_counts_say_when_some_are_missing(self):
        for others, uncounted in ([], False), ([unread("c2", "20", "bob")], True):
            town = gift_town(registry_source(helper(coins=100), *others))
            with mock.patch.object(gifting, "get_item", return_value=RAID):
                self.assertEqual(await gifting.get_item_count(town, RAID.name), (RAID, 5, uncounted))
            self.assertEqual(await gifting.get_all_item_count(town), ({RAID.name: 5}, uncounted))
            self.assertEqual(await gifting.get_coins_count(town), (100, uncounted))
            payload = await fetch_stock(town)
            self.assertEqual((payload["items"], payload.get("partial", False)), ({RAID.name: 5}, uncounted))


class ScrollQueue(AsyncTestCase):
    def make_town(self, source, *entries: ScrollType) -> RFChannel:
        town = make_town()
        town.channel_id = "a"
        town.update_events_routine_first_iteration = False
        town.restart_task = None
        town.event = RFChannelEvent.NONE
        town.scroll_queue = deque(QueuedScroll(scroll, None, None, "5", 12) for scroll in entries)
        town.scroll_queue_hold_until = 0.0
        town.events_known = True
        town.manager.helper_source = source
        return town

    async def test_waits_instead_of_refunding_while_the_stock_is_unknown(self):
        for name, source in {
            "not all read": registry_source(helper(scrolls=0), unread("c2", "20", "bob")),
            "not loaded": registry_source(helper(), loaded=False),
            "multichat down": multichat_source(),
        }.items():
            with self.subTest(name):
                town = self.make_town(source, ScrollType.RAID)
                send = mock.AsyncMock()
                add_credits = mock.AsyncMock()
                with mock.patch.object(ravenfallchannel, "send_multichat_command", send), \
                        mock.patch.object(ravenfallchannel.db_utils, "add_credits", add_credits), \
                        self.assertLogs("bot.ravenfallchannel", "ERROR") as logs:
                    for _ in range(3):
                        await town.scroll_queue_routine._coro(town)
                self.assertEqual(len(logs.output), 1)
                self.assertEqual(len(town.scroll_queue), 1)
                send.assert_not_awaited()
                add_credits.assert_not_awaited()
                town.send_chat_message.assert_not_awaited()

    async def test_queueing_says_unknown_rather_than_out_of_stock(self):
        town = self.make_town(registry_source(helper(scrolls=1), unread("c2", "20", "bob")), ScrollType.RAID)
        with self.assertRaises(StockUnknown):
            await town.add_scroll_to_queue("raid")
        town.manager.helper_source = registry_source(helper(scrolls=1))
        with self.assertRaises(OutOfStockError):
            await town.add_scroll_to_queue("raid")
        self.assertEqual(len(town.scroll_queue), 1)

    def test_a_count_above_zero_is_enough(self):
        counts = ScrollCounts(dict.fromkeys(SCROLL_NAMES, 1), dict.fromkeys(SCROLL_NAMES, 1), ("x",), ("x",))
        self.assertEqual(counts.in_town("Raid Scroll"), 1)


class Control(AsyncTestCase):
    async def test_nobody_can_be_controlled_until_the_helpers_are_known(self):
        for source in (registry_source(helper(), loaded=False), registry_source(), multichat_source()):
            with self.assertLogs("bot.cogs.control", "WARNING"):
                helpers = await get_helpers(SimpleNamespace(helper_source=source))
            self.assertIsNone(get_owner_characters(helpers))

    async def test_the_registrys_helpers(self):
        set_env(self, OWNER_TWITCH_USERNAME="Streamer")
        helpers = await get_helpers(SimpleNamespace(helper_source=registry_source(unread(), round_done=False)))
        self.assertEqual(get_owner_characters(helpers), {"alice", "streamer"})


class Manager(AsyncTestCase):
    ADDRESS = {"MULTICHAT_COMMAND_SERVER_HOST": "multichat.invalid", "MULTICHAT_COMMAND_SERVER_PORT": "1"}
    NO_ADDRESS = {"MULTICHAT_COMMAND_SERVER_HOST": "", "MULTICHAT_COMMAND_SERVER_PORT": ""}

    def make(self, **env) -> RFChannelManager:
        set_env(self, **env)
        return RFChannelManager([], None, SimpleNamespace(), {})

    async def test_picks_the_source(self):
        manager = self.make(HELPER_REGISTRY_ENABLED="0", HELPER_READS="", **self.ADDRESS)
        self.assertIsInstance(manager.helper_source, MultichatSource)
        self.assertIsNone(manager.helper_source.registry)
        manager = self.make(HELPER_REGISTRY_ENABLED="1", HELPER_READS="multichat", **self.ADDRESS)
        self.assertIs(manager.helper_source.registry, manager.helpers)
        self.assertIsNotNone(manager.helper_comparison)
        manager = self.make(HELPER_REGISTRY_ENABLED="1", HELPER_READS="registry", **self.NO_ADDRESS)
        self.assertIsInstance(manager.helper_source, RegistrySource)
        self.assertIsNone(manager.helper_comparison)
        with self.assertRaises(ConfigError):
            self.make(HELPER_REGISTRY_ENABLED="0", HELPER_READS="registry", **self.NO_ADDRESS)


class ScriptData(AsyncTestCase):
    def database(self) -> str:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "bot.db"
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript("""
                CREATE TABLE helper_accounts (twitch_id TEXT, login TEXT);
                CREATE TABLE helper_characters (char_id TEXT, twitch_id TEXT, char_index INTEGER, town_id TEXT);
                INSERT INTO helper_accounts VALUES ('10', 'alice');
                INSERT INTO helper_characters VALUES ('char-main', '10', 1, 'a'), ('c2', '10', 2, NULL);
            """)
        return str(path)

    async def test_characters_and_inventories(self):
        chars = helperdata.saved_characters(self.database(), {"a": "town a"})
        self.assertEqual(
            [(c["user_name"], c["index"], c["channel_id"], c["channel_name"]) for c in chars],
            [("alice", 1, "a", "town a"), ("alice", 2, None, None)],
        )
        payload = _payload(items=[make_item("Raid Scroll", 5), make_item("Bronze Sword", 1, equipped=True)])
        raven_char = ravenpy.Character(payload)
        chars[0]["id"] = raven_char.char_id.lower()
        rf = SimpleNamespace(get_character=mock.AsyncMock(return_value=raven_char))
        answer = (await helperdata.read_inventories(rf, chars[:1]))[0]
        self.assertEqual((answer["user_name"], answer["char_index"]), ("alice", 1))
        self.assertEqual({(i["amount"], i["equipped"]) for i in answer["items"]}, {(5, False), (1, True)})

    async def test_stops_rather_than_showing_part_of_the_stock(self):
        chars = helperdata.saved_characters(self.database())
        for get in (mock.AsyncMock(return_value=None), mock.AsyncMock(side_effect=OSError("down"))):
            with self.assertRaises(SystemExit):
                await helperdata.read_inventories(SimpleNamespace(get_character=get), chars[:1])
        with self.assertRaises(SystemExit):
            helperdata.saved_characters("no-such-folder/no.db")
