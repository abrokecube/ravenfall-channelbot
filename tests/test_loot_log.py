"""The loot log (bot/lootlog.py), the !loot command (bot/cogs/loot.py), and what towns record."""

import unittest
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot import lootlog
from bot.chatbursts import ChatBursts
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import Dispatcher, EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import TwitchMessageEvent
from bot.commands.global_context import GlobalContext
from bot.cogs.loot import LootCog
from bot.lootlog import (
    DEFAULT_WINDOW, RETENTION, Loot, LootCommand, LootRecorder, Term, answer, format_reply, format_time,
    parse_command, parse_filter, parse_reward, purge_old_loot, query, record_many,
)
from bot.ravenfallchannel import RFChannel
from database.models import Base, LootRecord, User
from shared_loc import shared_localization
from tests.async_case import AsyncTestCase
from utils.utils import unping
from tests.fake_chat import chat_manager

NOW = datetime(2026, 12, 9, 12, 0, 0)


class DBCase(AsyncTestCase):
    """A fresh in-memory database behind `lootlog.get_async_session`."""

    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(self.engine) as session:
                try:
                    yield session
                    await session.commit()
                except BaseException:
                    await session.rollback()
                    raise

        self.patch = mock.patch.object(lootlog, "get_async_session", session_factory)
        self.patch.start()

    async def asyncTearDown(self):
        self.patch.stop()
        await self.engine.dispose()

    async def rows(self) -> list[LootRecord]:
        async with AsyncSession(self.engine) as session:
            return list((await session.execute(select(LootRecord).order_by(LootRecord.id))).scalars().all())

    async def add(self, player, item, source="raid", *, ago=timedelta(hours=1), amount=1, event_id=None,
                  channel="100"):
        await record_many(channel, source, [Loot(player, item, amount)], event_id=event_id, found_at=NOW - ago)


class Filters(unittest.TestCase):
    def test_game_examples(self):
        q = parse_filter("raid")
        self.assertEqual(q.terms, [Term("source", frozenset({"raid", "break"}))])
        q = parse_filter("dungeon")
        self.assertEqual(q.terms, [Term("source", frozenset({"dungeon", "gate"}))])
        self.assertEqual(parse_filter("last raid").terms, [Term("last", frozenset({"raid", "break"}))])
        self.assertEqual(parse_filter("last dungeon").terms, [Term("last", frozenset({"dungeon", "gate"}))])
        self.assertEqual(parse_filter("Rune Sword").terms, [Term("item", "rune sword")])
        q = parse_filter("sword and raid")
        self.assertEqual((q.mode, q.terms),
                         ("and", [Term("item", "sword"), Term("source", frozenset({"raid", "break"}))]))
        q = parse_filter("raid or dungeon")
        self.assertEqual(q.mode, "or")
        self.assertEqual(len(q.terms), 2)
        # the game matches anything that contains raid or dungeon
        self.assertEqual(parse_filter("raids").terms, [Term("source", frozenset({"raid", "break"}))])

    def test_new_source_words(self):
        for word, source in (("tower", "tower"), ("gate", "gate"), ("break", "break"), ("hero wave", "hero wave"),
                             ("pirates", "pirates"), ("chest", "chest"), ("treasure", "treasure"),
                             ("found", "found"), ("egg", "egg"), ("quest", "quest"), ("token", "token")):
            self.assertEqual(parse_filter(word).terms, [Term("source", frozenset({source}))], word)
        self.assertEqual(parse_filter("last tower").terms, [Term("last", frozenset({"tower"}))])

    def test_a_bare_time_sets_the_window(self):
        for text, window in (("5d", timedelta(days=5)), ("from 5 days ago", timedelta(days=5)),
                             ("4 minutes ago", timedelta(minutes=4)), ("2d12h", timedelta(days=2, hours=12)),
                             ("a week", timedelta(days=7)), ("all", RETENTION), ("90d", RETENTION)):
            q = parse_filter(text)
            self.assertEqual((q.terms, q.window, q.window_set), ([], window, True), text)
        q = parse_filter("sword and 3d")
        self.assertEqual((q.terms, q.window), ([Term("item", "sword")], timedelta(days=3)))
        # short words aren't times
        self.assertEqual(parse_filter("am").terms, [Term("item", "am")])

    def test_window_default_flags_and_cap(self):
        self.assertEqual(parse_command("").query.window, DEFAULT_WINDOW)
        self.assertFalse(parse_command("").query.window_set)
        for text, window in (("--time=12h", timedelta(hours=12)), ("-t 3d", timedelta(days=3)),
                             ("--time 30d", RETENTION), ("--time=90d", RETENTION), ("-t all", RETENTION)):
            cmd = parse_command(text)
            self.assertEqual((cmd.query.window, cmd.error), (window, None), text)
        cmd = parse_command("raid -t 7d")
        self.assertEqual((cmd.query.text, cmd.query.window), ("raid", timedelta(days=7)))
        self.assertIn("Couldn't understand the time", parse_command("-t soon").error)

    def test_player_flag(self):
        for text in ("-p Bob", "--player=@Bob", "--player bob", "sword -p BOB"):
            self.assertEqual(parse_command(text).player, "bob", text)
        self.assertEqual(parse_command("sword -p bob").query.text, "sword")
        self.assertIsNone(parse_command("sword").player)


class Formats(unittest.TestCase):
    def test_format_time_like_the_game(self):
        cases = {5: "5s", 61: "1m 1s", 125: "2m 5s", 3600: "1h", 7440: "2h 4m", 3660: "1h",
                 97200: "1d 3h", 100000: "1d 3h 46m"}
        for seconds, text in cases.items():
            self.assertEqual(format_time(timedelta(seconds=seconds)), text, seconds)

    def test_reply_is_newest_first_like_get_loot(self):
        rows = [
            lootlog.LootRow("a", "Gold Egg", 1, "egg", "100", "e3", NOW - timedelta(hours=5)),
            lootlog.LootRow("a", "Iron Ore", 3, "dungeon", "100", "e1", NOW - timedelta(hours=2, minutes=4)),
            lootlog.LootRow("a", "Dragon Sword", 1, "raid", "100", "e2", NOW - timedelta(days=1, hours=3)),
        ]
        self.assertEqual(format_reply(rows, NOW), "3x Iron Ore - from dungeon 2h 4m ago. Gold Egg - from egg 5h ago. "
                                                  "Dragon Sword - from raid 1d 3h ago.")
        found = lootlog.LootRow("a", "Rune Axe", 1, "found", "100", "e4", NOW - timedelta(minutes=3))
        self.assertEqual(format_reply([found], NOW), "Rune Axe - found 3m 0s ago.")

    def test_parse_reward(self):
        self.assertEqual(parse_reward("1,000 coins and 500 Woodcutting exp and a Dragon Sword"), [("Dragon Sword", 1)])
        self.assertEqual(parse_reward("1,000 coins"), [])
        self.assertEqual(parse_reward("250 coins and an Emerald"), [("Emerald", 1)])
        self.assertEqual(parse_reward(
            "250 coins and a Woodcutting Exp Book (your Woodcutting is at the top level, so its exp came as a "
            "book: !use woodcutting book <skill> gives it to Woodcutting)"), [("Woodcutting Exp Book", 1)])
        self.assertEqual(parse_reward("1,000 coins, 5 Dragon Sword and 100 loyalty points"), [("Dragon Sword", 5)])
        self.assertEqual(parse_reward("3 Halloween Token"), [("Halloween Token", 3)])
        self.assertEqual(parse_reward("250 coins, a Rune Sword and a new look for your boat (sails, see !boat looks)"),
                         [("Rune Sword", 1)])
        self.assertEqual(parse_reward("nothing but sand"), [])
        self.assertEqual(parse_reward("none"), [])


class Storage(DBCase):
    async def test_one_batch_shares_an_event_and_adds_up_repeats(self):
        async with AsyncSession(self.engine) as session:
            session.add(User(twitch_id=42, name="Alice"))
            await session.commit()
        n = await record_many("100", "dungeon", [Loot("Alice", "Iron Ore"), Loot("ALICE", "Iron Ore"),
                                                 Loot("bob", "Ruby")], found_at=NOW)
        self.assertEqual(n, 2)
        rows = await self.rows()
        self.assertEqual({(r.player_name, r.item_name, r.amount, r.user_id) for r in rows},
                         {("alice", "Iron Ore", 2, "42"), ("bob", "Ruby", 1, None)})
        self.assertEqual(len({r.event_id for r in rows}), 1)

    async def test_purge_boundary(self):
        await self.add("a", "Old", ago=RETENTION + timedelta(seconds=1))
        await self.add("a", "Edge", ago=RETENTION)
        await self.add("a", "New", ago=timedelta(days=1))
        self.assertEqual(await purge_old_loot(NOW), 1)
        self.assertEqual([r.item_name for r in await self.rows()], ["Edge", "New"])

    async def test_window_and_filters(self):
        await self.add("a", "Rune Sword", "raid", ago=timedelta(hours=1))
        await self.add("a", "Iron Ore", "dungeon", ago=timedelta(hours=2))
        await self.add("a", "Gate Gem", "gate", ago=timedelta(hours=3))
        await self.add("a", "Old Sword", "raid", ago=timedelta(days=3))
        await self.add("b", "Bob Sword", "raid", ago=timedelta(hours=1))

        async def items(text, player="a"):
            q = parse_command(text).query
            q.player = player
            return [r.item for r in (await query(q, now=NOW))[0]]

        self.assertEqual(await items(""), ["Rune Sword", "Iron Ore", "Gate Gem"])
        self.assertEqual(await items("sword"), ["Rune Sword"])
        self.assertEqual(await items("sword -t 5d"), ["Rune Sword", "Old Sword"])
        self.assertEqual(await items("5d and sword"), ["Rune Sword", "Old Sword"])
        self.assertEqual(await items("dungeon"), ["Iron Ore", "Gate Gem"])
        self.assertEqual(await items("gate"), ["Gate Gem"])
        self.assertEqual(await items("raid or gate"), ["Rune Sword", "Gate Gem"])
        self.assertEqual(await items("sword and dungeon"), [])
        self.assertEqual(await items("", player="b"), ["Bob Sword"])

    async def test_last_raid_and_last_dungeon(self):
        await self.add("a", "First", "raid", ago=timedelta(hours=5), event_id="r1")
        await self.add("a", "Second", "raid", ago=timedelta(hours=1), event_id="r2")
        await self.add("a", "Second B", "raid", ago=timedelta(hours=1), event_id="r2")
        await self.add("a", "Deep", "dungeon", ago=timedelta(days=4), event_id="d1")
        await self.add("b", "Bobs", "raid", ago=timedelta(minutes=5), event_id="r3")

        async def items(text):
            q = parse_filter(text)
            q.player = "a"
            return sorted(r.item for r in (await query(q, now=NOW))[0])

        self.assertEqual(await items("last raid"), ["Second", "Second B"])
        # the last dungeon is found however old it is, within the 30 days
        self.assertEqual(await items("last dungeon"), ["Deep"])
        self.assertEqual(await items("last tower"), [])


class Answers(DBCase):
    async def answer(self, text, asker="alice", upload=None, towns=None, here="100"):
        upload = upload or mock.AsyncMock(return_value="https://paste/x")
        self.upload = upload
        return await answer(parse_command(text), asker=asker, towns=towns or {"100": "town1", "200": "town2"},
                            upload=upload, here=here, now=NOW)

    async def test_loot_from_other_towns_names_its_town(self):
        await self.add("alice", "Iron Ore", "dungeon", amount=3, ago=timedelta(hours=2, minutes=4))
        await self.add("alice", "Dragon Sword", "raid", ago=timedelta(days=1, hours=3), channel="200")
        await self.add("alice", "Rune Axe", "found", ago=timedelta(days=1, hours=4), channel="300")
        self.assertEqual(await self.answer(""), "3x Iron Ore - from dungeon 2h 4m ago. Dragon Sword - from raid in "
                                                f"{unping('town2')} 1d 3h ago. Rune Axe - found in another town 1d 4h ago.")
        self.assertEqual(await self.answer("", here="200"), f"3x Iron Ore - from dungeon in {unping('town1')} 2h 4m ago. "
                                                            "Dragon Sword - from raid 1d 3h ago. Rune Axe - found in "
                                                            "another town 1d 4h ago.")

    async def test_the_paste_keeps_its_town_column(self):
        for i in range(30):
            await self.add("alice", f"Very Long Item Name {i:02}", "tower", ago=timedelta(minutes=10 + i),
                           channel="200" if i % 2 else "100")
        text = await self.answer("")
        self.assertTrue(text.startswith("Very Long Item Name 00 - from tower 10m 0s ago. Very Long Item Name 01 - "
                                        f"from tower in {unping('town2')} 11m 0s ago."), text)
        paste = self.upload.await_args.args[0]
        self.assertIn("**Towns:** town1, town2", paste)
        self.assertIn("| Town", paste)
        self.assertNotIn(" in town", paste)

    async def test_empty_results_use_the_game_wording(self):
        self.assertEqual(await self.answer(""), "You have not looted anything yet (last 2 days).")
        self.assertEqual(await self.answer("sword"), "The filter 'sword' did not yield any result (last 2 days).")
        self.assertEqual(await self.answer("-t 12h"), "You have not looted anything yet (last 12 hours).")
        self.assertEqual(await self.answer("-p bob"), "bob has not looted anything yet (last 2 days).")

    async def test_short_reply_goes_to_chat(self):
        await self.add("alice", "Iron Ore", "dungeon", amount=3, ago=timedelta(hours=2, minutes=4))
        await self.add("alice", "Dragon Sword", "raid", ago=timedelta(days=1, hours=3))
        self.assertEqual(await self.answer(""), "3x Iron Ore - from dungeon 2h 4m ago. Dragon Sword - from raid 1d 3h ago.")
        self.upload.assert_not_awaited()
        self.assertEqual(await self.answer("-p ALICE", asker="bob"),
                         "alice: 3x Iron Ore - from dungeon 2h 4m ago. Dragon Sword - from raid 1d 3h ago.")

    async def test_long_reply_goes_to_a_paste(self):
        for i in range(30):
            await self.add("alice", f"Very Long Item Name {i:02}", "tower", ago=timedelta(minutes=10 + i))
        text = await self.answer("")
        self.assertEqual(text, "Very Long Item Name 00 - from tower 10m 0s ago. Very Long Item Name 01 - from tower "
                               "11m 0s ago. Very Long Item Name 02 - from tower 12m 0s ago. ✦ More: https://paste/x")
        paste = self.upload.await_args.args[0]
        self.assertTrue(self.upload.await_args.kwargs["markdown"])
        self.assertIn("# Loot · alice · town1", paste)
        self.assertIn("**Town:** town1", paste)
        self.assertIn("**Window:** last 2 days", paste)
        self.assertIn("30 items. Only includes loot announced in chat.", paste)
        self.assertIn("## By item", paste)
        self.assertIn("| Very Long Item Name 29 | 1 | 1 | tower |", paste)
        self.assertIn("## All loot", paste)

    async def test_paste_shows_drops_count_only_when_items_are_stacked(self):
        for i in range(25):
            await self.add("alice", f"Very Long Stacked Item {i:02}", "dungeon", amount=2 if i == 0 else 1,
                           ago=timedelta(minutes=10 + i))
        await self.answer("")
        paste = self.upload.await_args.args[0]
        self.assertIn("26 items across 25 drops. Only includes loot announced in chat.", paste)

    async def test_clear_does_nothing(self):
        await self.add("alice", "Ruby")
        self.assertIsNone(await self.answer("clear"))
        self.assertEqual(len(await self.rows()), 1)


class FakeTown:
    def __init__(self, name, channel_id):
        self.channel_name = name
        self.channel_id = channel_id


class FakeManager:
    def __init__(self, *towns):
        self.channels = list(towns)

    def get_channel(self, *, channel_id=None, channel_name=None):
        return next((t for t in self.channels if t.channel_name == channel_name or t.channel_id == channel_id), None)


class Command(DBCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.global_ctx = GlobalContext()
        self.global_ctx.ravenfall_manager = FakeManager(FakeTown("town1", "2002"))
        self.event_manager = EventManager(self.global_ctx)
        self.event_manager.add_dispatcher(CommandDispatcher(prefix="!", dispatcher_id=Dispatcher.Command))
        with mock.patch.object(LootCog.purge, "start"):
            await self.event_manager.add_cog(LootCog)
        self.chat = mock.AsyncMock()

    async def asyncTearDown(self):
        LootCog.purge.cancel()
        await super().asyncTearDown()

    async def say(self, text, room="town1", user="alice"):
        event = TwitchMessageEvent(
            platform=EventSource.Twitch, data=mock.Mock(), text=text, id="msg-1",
            author_login=user, author_name=user, author_id=user, author_roles={UserRole.USER},
            room_name=room, room_id="2002", bot_user_login="bot", bot_user_name="bot", bot_user_id="3003",
            bot_twitch=mock.Mock(), channel_twitch=None, twitch_chat=self.chat,
        )
        self.chat.send_message.reset_mock()
        await self.event_manager.process_event(event)
        return [call.args[1] for call in self.chat.send_message.call_args_list]

    async def test_loot_replies_from_the_log(self):
        await record_many("2002", "raid", [Loot("alice1", "Ruby")])
        sent = await self.say("!loot", user="alice1")
        self.assertEqual(len(sent), 1)
        self.assertRegex(sent[0], r"^Ruby - from raid \d+s ago\.$")

    async def test_loot_clear_makes_no_reply_and_keeps_the_rows(self):
        await record_many("2002", "raid", [Loot("alice2", "Ruby")])
        self.assertEqual(await self.say("!loot clear", user="alice2"), [])
        self.assertEqual(len(await self.rows()), 1)

    async def test_flags_reach_the_log(self):
        await record_many("2002", "raid", [Loot("bob", "Ruby")])
        sent = await self.say("!loot -p bob -t 30d", user="alice3")
        self.assertEqual(len(sent), 1)
        self.assertRegex(sent[0], r"^bob: Ruby - from raid \d+s ago\.$")

    async def test_only_in_towns(self):
        self.assertEqual(await self.say("!loot", room="elsewhere", user="alice4"), [])


# --- [ towns ] ----------------------------------------------------------------

TOWER_CLEARED = ("Floor {floor}, part {part} cleared by {players} player(s). Each got {coins} coins, "
                 "and the chest held {items} item(s).")
RAID_WON = "Victorious!! The raid boss was slain and yielded {itemCount} item treasures!"
RAID_START = "A level {raidLevel} raid boss has appeared! Help fight him by typing !raid"
BREAK_START = ("{name} (level {level}) has broken out on {island}! Its horde goes for anyone there. "
               "Type !raid to fight it.")
DUNGEON_START = "{dungeonName} is available. Type !dungeon to join."
GATE_START = ("{gate} has opened (floor {floor}): {goal}. Its guardian is {boss}, level {level}. "
              "Type !dungeon to join.")
DUNGEON_WON = "Victorious!! The dungeon boss was slain and yielded {itemCount} item treasures!"


def system(fmt, *args):
    return {
        "Identifier": "message", "Format": fmt, "Args": list(args), "CorrelationId": "",
        "Recipent": {"Platform": "system", "PlatformUserName": "", "PlatformId": "", "CharacterId": ""},
    }


def reply(user, fmt, *args):
    return {
        "Identifier": "message", "Format": fmt, "Args": list(args), "CorrelationId": "",
        "Recipent": {"Platform": "twitch", "PlatformUserName": user, "PlatformId": "77", "CharacterId": "c"},
    }


class Towns(DBCase):
    def make_town(self) -> RFChannel:
        town = RFChannel.__new__(RFChannel)
        town.manager = chat_manager()
        town.channel_name = "town"
        town.channel_id = "100"
        town.rfloc = shared_localization()
        town.named_observes = deque()
        town.island_info_requests = deque()
        town.auto_end_ravebridge = False
        town.ravenfall_loc_strings_path = None
        town.scroll_uses = deque()
        town.record_character = mock.AsyncMock()
        town.process_auto_raid_sessionless = mock.AsyncMock()
        town.get_player = mock.AsyncMock(return_value=None)
        town.loot_event = None
        town.loot = LootRecorder("100", event_kind=lambda: town.loot_event)
        self.sent = []

        async def send(text):
            self.sent.append(text)

        town.chat_bursts = ChatBursts(send, town="town", quiet=0.05, max_hold=0.5, drop_quiet=0.05,
                                      drop_quiet_with_header=0.4, drop_max_hold=3, on_drops=town.loot.on_drops)
        return town

    async def feed(self, town, *messages):
        for m in messages:
            await town.process_ravenfall_message(m, None)
        await town.chat_bursts.flush()
        await town.loot.wait()

    async def loot(self):
        return sorted((r.source, r.player_name, r.item_name, r.amount) for r in await self.rows())

    async def test_get_loot_is_dropped(self):
        town = self.make_town()
        town.record_user = mock.AsyncMock()
        town.record_sender_data = mock.AsyncMock()
        message = {"Identifier": "get_loot", "CorrelationId": "c1", "Args": [],
                   "Sender": {"PlatformId": "123", "Username": "alice", "Color": "", "DisplayName": "alice"}}
        self.assertIsNone(await town.process_ravenbot_message(message, None))

    async def test_a_burst_after_tower_cleared_is_tower_loot(self):
        town = self.make_town()
        await self.feed(town, system(TOWER_CLEARED, "3", "2", "2", "1,000", "3"),
                        system("Rune Sword was found by aaa and bbb. Ruby was found by aaa."))
        self.assertEqual(await self.loot(), [("tower", "aaa", "Ruby", 1), ("tower", "aaa", "Rune Sword", 1),
                                             ("tower", "bbb", "Rune Sword", 1)])
        self.assertEqual(len({r.event_id for r in await self.rows()}), 1)

    async def test_a_burst_with_no_announcement_is_a_chest(self):
        town = self.make_town()
        await self.feed(town, system("Ruby was found by aaa."))
        self.assertEqual(await self.loot(), [("chest", "aaa", "Ruby", 1)])

    async def test_an_old_announcement_does_not_count(self):
        town = self.make_town()
        town.loot.announcement("tower_cleared")
        source, at = town.loot.last_announcement
        town.loot.last_announcement = (source, at - 60)
        await self.feed(town, system("Ruby was found by aaa."))
        self.assertEqual(await self.loot(), [("chest", "aaa", "Ruby", 1)])

    async def test_victory_lines_name_raids_dungeons_gates_and_breaks(self):
        town = self.make_town()
        await self.feed(town, system(RAID_WON, "1"), system("Ruby was found by aaa."))
        # a dungeon victory with no event seen is a dungeon
        await self.feed(town, system(DUNGEON_WON, "1"), system("Emerald was found by aaa."))
        await self.feed(town, system(GATE_START, "A C-rank gate to the Crypt", "3", "Clear 5 waves", "Lich", "90"))
        await self.feed(town, system(DUNGEON_WON, "2"), system("Sapphire was found by aaa and aaa."))
        await self.feed(town, system(DUNGEON_START, "The Basement"))
        await self.feed(town, system(DUNGEON_WON, "1"), system("Topaz was found by aaa."))
        # a won break posts the dungeon victory line (a game bug)
        await self.feed(town, system(BREAK_START, "Break: Lich", "90", "Kyo"))
        await self.feed(town, system(DUNGEON_WON, "1"), system("Opal was found by aaa."))
        # a classic raid after it: a dungeon line now comes from a dungeon the bot didn't see
        await self.feed(town, system(RAID_START, "120"))
        await self.feed(town, system(DUNGEON_WON, "1"), system("Jade was found by aaa."))
        self.assertEqual(await self.loot(), [
            ("break", "aaa", "Opal", 1), ("dungeon", "aaa", "Emerald", 1), ("dungeon", "aaa", "Jade", 1),
            ("dungeon", "aaa", "Topaz", 1), ("gate", "aaa", "Sapphire", 2), ("raid", "aaa", "Ruby", 1),
        ])

    async def test_a_won_break_on_the_raid_line_is_a_break(self):
        # v0.9.8.4a: a won break posts the raid victory line
        town = self.make_town()
        await self.feed(town, system(BREAK_START, "Break: Lich", "90", "Kyo"))
        await self.feed(town, system(RAID_WON, "1"), system("Opal was found by aaa."))
        await self.feed(town, system(RAID_START, "120"))
        await self.feed(town, system(RAID_WON, "1"), system("Ruby was found by aaa."))
        # a gate before it doesn't make a raid line a gate
        await self.feed(town, system(GATE_START, "A C-rank gate to the Crypt", "3", "Clear 5 waves", "Lich", "90"))
        await self.feed(town, system(RAID_WON, "1"), system("Jade was found by aaa."))
        self.assertEqual(await self.loot(), [
            ("break", "aaa", "Opal", 1), ("raid", "aaa", "Jade", 1), ("raid", "aaa", "Ruby", 1),
        ])

    async def test_a_gate_message_after_a_missed_spawn_makes_it_a_gate(self):
        town = self.make_town()
        await self.feed(town, system(DUNGEON_START, "The Basement"))
        town.event_info.update("gate_guardian", {"boss": "Lich", "level": "90"})
        town.note_loot_event_message("gate_guardian")
        await self.feed(town, system(DUNGEON_WON, "1"), system("Ruby was found by aaa."))
        self.assertEqual(await self.loot(), [("gate", "aaa", "Ruby", 1)])

    async def test_break_loot_matches_raid_and_break(self):
        town = self.make_town()
        town.loot_event = lootlog.BREAK
        await self.feed(town, system(DUNGEON_WON, "1"), system("Ruby was found by aaa."))
        for text in ("raid", "break", "last raid"):
            q = parse_filter(text)
            q.player = "aaa"
            rows = (await query(q))[0]
            self.assertEqual([r.item for r in rows], ["Ruby"], text)
        q = parse_filter("dungeon")
        q.player = "aaa"
        self.assertEqual((await query(q))[0], [])

    async def test_one_player_messages_are_recorded(self):
        town = self.make_town()
        cases = [
            (system("{player} found a {item} in the pirates' treasure!", "aaa", "Gold Ring"),
             ("treasure", "aaa", "Gold Ring", 1)),
            (reply("bbb", "You dig at the X on {island} and up comes a little chest: {found}!", "Kyo",
                   "100 coins and a Ruby"), ("treasure", "bbb", "Ruby", 1)),
            (reply("ccc", "You uncork the bottle and out slides a Treasure Map! The X is on {island}. Go there "
                          "and !use treasure map to dig.", "Heim"), ("treasure", "ccc", "Treasure Map", 1)),
            (reply("ddd", "You found a {itemName}!", "Rune Axe"), ("found", "ddd", "Rune Axe", 1)),
            (reply("eee", "You found and equipped a {itemName}!", "Rune Helm"), ("found", "eee", "Rune Helm", 1)),
            (system("{player} found a {egg}! !pets hatch puts it in the stable to warm.", "fff", "Goose Egg"),
             ("egg", "fff", "Goose Egg", 1)),
            (system("{player} has played {days} days in a row and found a {egg}! !pets hatch puts it in the "
                    "stable to warm.", "ggg", 7, "Lamb Egg"), ("egg", "ggg", "Lamb Egg", 1)),
            (system("{player} came across a {egg} while gathering (Nest Finder)! !pets hatch puts it in the "
                    "stable to warm.", "hhh", "Boar Egg"), ("egg", "hhh", "Boar Egg", 1)),
            (system("{player} added the most to the stream's quest and found a {egg}!", "iii", "Lion Egg"),
             ("egg", "iii", "Lion Egg", 1)),
            (reply("jjj", "Quest done: {quest}! You got {reward}. Daily streak: {streak}.", "Chop 10 logs",
                   "100 coins and 50 Woodcutting exp and a Ruby", 3), ("quest", "jjj", "Ruby", 1)),
            (reply("kkk", "Weekly quest done: {quest}! You got {reward}.", "Mine", "500 coins and a Emerald"),
             ("quest", "kkk", "Emerald", 1)),
            (reply("lll", "{event} quest done: {quest}! You got {reward}.", "Halloween", "Carve",
                   "100 coins and a Pumpkin"), ("quest", "lll", "Pumpkin", 1)),
            (reply("mmm", "{chain} finished! {ending} You got {reward} and the title {title} (wear it with !title).",
                   "The Lost Ring", "The end.", "1,000 coins and a Gold Ring", "the Finder"),
             ("quest", "mmm", "Gold Ring", 1)),
            (system("{player} finished the bounty {quest} and got {reward}! {left} of {winners} rewards left.",
                    "nnn", "Kill 5", "100 coins and 2 Ruby", 1, 3), ("quest", "nnn", "Ruby", 2)),
            (reply("ooo", "You were rewarded {amount} {tokenName}(s)!", 3, "Halloween Token"),
             ("token", "ooo", "Halloween Token", 3)),
            (reply("ppp", "You won a {tokenName}!", "Christmas Token"), ("token", "ppp", "Christmas Token", 1)),
        ]
        for message, expected in cases:
            await self.feed(town, message)
            rows = await self.rows()
            self.assertEqual((rows[-1].source, rows[-1].player_name, rows[-1].item_name, rows[-1].amount),
                             expected, message["Format"])
        self.assertEqual(len(await self.rows()), len(cases))
        self.assertEqual((await self.rows())[3].user_id, "77")  # a reply knows its player's Twitch id
        town.chat_bursts.cancel()


if __name__ == "__main__":
    unittest.main()
