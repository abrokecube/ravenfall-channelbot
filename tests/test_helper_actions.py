"""What the helpers do in the game (bot/helpers/actions.py): scrolls, joins, relogs, commands.

`FakeTown` plays a town's game, middleman and RavenBot: it answers queries and lets each test
decide what a command does. Sleeping moves a fake clock.
"""

from __future__ import annotations

import asyncio
import json
import threading
import unittest
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot import middleman
from bot.helpers import actions as module
from bot.helpers.actions import (
    EXP_SCROLL,
    RELOG,
    RESTART,
    RESTORE_TRIES,
    SCROLLS,
    HelperActions,
    ScrollKind,
    ScrollOutcome,
    _Lock,
)
from bot.helpers.refresh import AccountRead
from bot.helpers.registry import HelperAccount, HelperCharacter, HelperItem, HelperRegistry
from bot.models import RFChannelSubEvent
from bot.townlink import NO_ID, TownLink
from database import models
from database.utils import load_helper_leavers
from tests.async_case import AsyncTestCase
from tests.shared_loc import shared_localization

NOW = 1_800_000_000.0
USED, NONE_LEFT, BLOCKED, UNKNOWN = (
    ScrollOutcome.USED, ScrollOutcome.NONE_LEFT, ScrollOutcome.BLOCKED, ScrollOutcome.UNKNOWN)
RAID, DUNGEON, FERRY, TOWER = ScrollKind.RAID, ScrollKind.DUNGEON, ScrollKind.FERRY, ScrollKind.TOWER

TEXT = {
    "raid_scroll_used": "You have used a Raid Scroll.",
    "raid_scrolls_missing":
        "You do not have any Raid Scrolls! Redeem them under streamer loyalty on the website.",
    "raid_active": "There is already an active raid.",
    "server_error": "Server was not able to give back a valid response. Uh oh.. BUG!",
    "not_playing": "You are not currently playing. Use !join to start playing!",
    "ferry_full": "The ferry boost is close to its {cap} limit ({boostTime} left), so your {itemName} was kept.",
    "ferry_used": "You have used {itemName}. The ferry will now move faster for {boostTime0}.",
    "tower_back": "Every tower boss your stream has beaten is back already: go to its part and !tower boss "
                  "to fight it. Your scroll is kept.",
    "tower_read": "{player} reads a Tower Boss Scroll: every tower boss the stream has beaten is back ({count} "
                  "called back)! Go to a boss's part (!tower 1-10) and !tower boss to fight it.",
    "exp_one": "You have used an Exp Multiplier Scroll. The multiplier is now at {multiplier}.",
    "exp_many": "You have used {scrollCount} Exp Multiplier Scrolls. The multiplier is now at {multiplier}.",
    "exp_maxed": "The maximum multiplier has already been reached.",
    "exp_none": "You do not have any Exp Multiplier Scrolls! Redeem them under streamer loyalty on the website.",
    "exp_error": "Unable to use any scrolls at this time, game may be out of sync. Try again later. "
                 "Error has been logged.",
    "ferry_failed": "{itemName} can not be used right now.",
    "tower_failed": "The tower is not ready yet. Try again in a moment.",
}
TIMEOUT = {"success": True, "timeout": True, "responses": []}
REFUSED = {"success": False, "error": "No client connected"}
BROKE_OFF = {"success": False, "error": "Failed to connect to middleman API: Server disconnected"}


def reply(key: str, *args) -> dict:
    message = {"Identifier": "message", "Format": TEXT.get(key, key), "Args": list(args), "CorrelationId": "x",
               "Recipent": {"Platform": "twitch"}}
    return {"success": True, "timeout": False, "responses": [message]}


def player(char_id: str, name: str, **row) -> dict:
    return {"id": char_id.upper(), "name": name, "training": "Fishing", "autojoin": {"raid": 0}, **row}


class FakeTown:
    """A town with its game. `commands` says what a command does (a function) or answers."""

    def __init__(self, town_id="1", name="town"):
        self.channel_id, self.channel_name = town_id, name
        self.helper_commands = "bot"
        self.ravenbot_prefixes = ("!",)
        self.rfloc = shared_localization()
        self.sub_event = RFChannelSubEvent.NONE
        self.scroll_uses = deque()
        self.ravenfall_message_listeners = []
        self.channel_post_restart_lock = asyncio.Lock()
        self.restarting = False
        self.answers = True
        self.players: dict[str, dict] = {}
        self.rows = {
            "raid": {"started": False, "count": 3},
            "dungeon": {"started": False, "count": 5, "enemies": 0},
            "ferry": {"boost": {"isactive": False, "remainingtime": 0}},
            "multiplier": {"active": False, "multiplier": 1},
        }
        self.sent: list[tuple[str, dict, object]] = []  # (identifier, sender, content)
        self.shown: list[str] = []
        self.say_game_answer = mock.AsyncMock(return_value=True)  # hosted towns only
        self.commands = {"leave": self.leaves, "join": self.joins}
        self.link = SimpleNamespace(
            hosted=False, send_to_game=self.to_game, send_join=self.to_game,
            send_to_game_and_wait=self.to_game_and_wait, send_to_ravenbot=self.to_ravenbot,
        )

    def is_restarting(self):
        return self.restarting

    async def get_players(self, **_freshness):
        return [dict(row) for row in self.players.values()] if self.answers else None

    async def get_one_row(self, table, **_freshness):
        return dict(self.rows[table]) if self.answers else None

    async def to_game(self, message):
        return await self.to_game_and_wait(message)

    async def to_game_and_wait(self, message, timeout=30):
        data = json.loads(message)
        self.sent.append((data["Identifier"], data["Sender"], json.loads(data["Content"])))
        answer = self.commands.get(data["Identifier"], TIMEOUT)
        if callable(answer):
            answer = answer(data["Sender"], json.loads(data["Content"]))
        if answer is TIMEOUT:
            await asyncio.sleep(timeout)
        return answer or {"success": True}

    async def to_ravenbot(self, message):
        self.shown.append(json.loads(message)["Format"])
        return {"success": True}

    # What a working game does
    def leaves(self, sender, _content):
        self.players = {i: row for i, row in self.players.items() if row["name"] != sender["Username"]}

    def joins(self, sender, _content):
        char_id = f"{sender['Username']}{sender['Identifier']}"
        self.players[char_id] = player(char_id, sender["Username"])

    def names(self, identifier):
        return [sender["Username"] for sent, sender, _ in self.sent if sent == identifier]


class ActionsCase(AsyncTestCase):
    async def asyncSetUp(self):
        self.now = NOW
        real_sleep = asyncio.sleep

        async def sleep(seconds, result=None):
            self.now += seconds
            await real_sleep(0)
            return result

        self.town = FakeTown()
        self.other = FakeTown("2", "other")
        self.senders: dict[str, dict] = {}  # the recorded sender data by login
        self.reads: list[str] = []  # the accounts read from RavenNest
        self.ravennest: dict[str, AccountRead] = {}  # what it says, by default the same as the registry
        for patcher in (
            mock.patch("asyncio.sleep", sleep),
            mock.patch.object(module, "get_sender_str", mock.AsyncMock(side_effect=self.seen_sender)),
            mock.patch.object(module, "get_settings", lambda: SimpleNamespace(
                owner_twitch_id="99", owner_twitch_username="owner")),
            mock.patch.object(module, "read_account", self.read_account),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(models.Base.metadata.create_all)

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(engine) as session:
                yield session
                await session.commit()

        self.session = session_factory
        self.registry = HelperRegistry(session_factory, clock=lambda: self.now)
        self.registry.loaded = True
        self.registry.finish_round()
        self.manager = SimpleNamespace(
            helpers=self.registry, channels=[self.town, self.other], town_shutdown=SimpleNamespace(held=set()),
            rfapi=None)
        self.actions = self.new_actions()

    def new_actions(self) -> HelperActions:
        """As after a restart of the bot."""
        return HelperActions(self.manager, session_factory=self.session, clock=lambda: self.now)

    async def read_account(self, _rfapi, twitch_id, *, timeout):
        self.reads.append(twitch_id)
        same = [replace(c, read_at=self.now) for c in self.registry.characters(twitch_id=twitch_id)]
        return self.ravennest.get(twitch_id, AccountRead(same))

    async def seen_sender(self, _channel, login, safe=False):
        return self.senders.get(login, {"Username": login, "Platform": "twitch", "PlatformId": None})

    def add(self, login, twitch_id, *, index=1, town="1", in_game: bool | None = True, never_random=False,
            read_at: float | None = NOW, row=None, **items) -> HelperCharacter:
        """A helper with items like raid=2, in its town's game if `in_game`."""
        names = {"raid": "Raid Scroll", "dungeon": "Dungeon Scroll", "ferry": "Ferry Scroll",
                 "tower": "Tower Boss Scroll", "exp": EXP_SCROLL}
        char = HelperCharacter(
            char_id=f"{login}{index}", twitch_id=twitch_id, login=login, index=index, town_id=town, in_game=in_game,
            read_at=read_at, name=login, items=tuple(HelperItem(k, names[k], n) for k, n in items.items()),
        )
        self.registry._accounts.setdefault(twitch_id, HelperAccount(twitch_id, login, never_random))
        self.registry._characters[char.char_id] = char
        if in_game:
            place = next(t for t in self.manager.channels if t.channel_id == town)
            place.players[char.char_id] = player(char.char_id, login, **(row or {}))
        return char

    def stock(self, char_id, item) -> int:
        char = next(c for c in self.registry.characters() if c.char_id == char_id)
        return next((i.amount for i in char.items if i.item_id == item), 0)

    async def leavers(self):
        async with self.session() as session:
            return await load_helper_leavers(session)

    def assertResult(self, result, outcome, used=0):
        self.assertEqual((result.outcome, result.used), (outcome, used), result)


class Definitions(unittest.TestCase):
    def test_every_reply_key_exists(self):
        with open("data/definitions.yaml", encoding="utf-8") as file:
            keys = {line.split(":")[0].strip() for line in file if line[:1].isalpha()}
        wanted = set().union(*(s.used | s.none | s.kept for s in SCROLLS.values()))
        wanted |= module.EXP_USED | module.EXP_REFUSED | {module.EXP_MAXED}
        self.assertEqual(wanted - keys, set())


class UseScroll(ActionsCase):
    async def test_used(self):
        self.add("alice", "10", raid=2)
        self.town.commands["raid_force"] = reply("raid_scroll_used")
        result = await self.actions.use_scroll(self.town, RAID)
        self.assertResult(result, USED, 1)
        self.assertEqual((result.message, result.shown), ("You have used a Raid Scroll.", True))
        self.assertEqual(self.town.shown, ["You have used a Raid Scroll."])
        self.assertEqual(self.stock("alice1", "raid"), 1)
        self.assertEqual(len(self.town.scroll_uses), 1)

    async def test_sender_is_the_helper_without_any_role(self):
        self.senders["alice"] = {
            "Username": "alice", "DisplayName": "Alice", "Color": "#123456", "PlatformId": "10", "IsModerator": True,
            "IsBroadcaster": True, "IsGameAdministrator": True, "IsVip": True, "IsSubscriber": True, "SubTier": 1,
        }
        self.add("alice", "10", index=2, raid=1)
        self.town.commands["raid_force"] = reply("raid_scroll_used")
        await self.actions.use_scroll(self.town, RAID)
        _, sender, content = self.town.sent[0]
        self.assertEqual(content, {})
        self.assertEqual(
            [sender[k] for k in ("Username", "Platform", "PlatformId", "Identifier", "Color", "DisplayName", "IsVip")],
            ["alice", "twitch", "10", "2", "#123456", "Alice", True])
        self.assertFalse(any(
            sender[k] for k in ("IsBroadcaster", "IsModerator", "IsGameAdministrator", "IsGameModerator")))

    async def test_saved_sender_of_someone_else_is_not_used(self):
        self.senders["alice"] = {"DisplayName": "Impostor", "PlatformId": "666", "IsVip": True}
        self.add("alice", "10", raid=1)
        self.town.commands["raid_force"] = reply("raid_scroll_used")
        await self.actions.use_scroll(self.town, RAID)
        sender = self.town.sent[0][1]
        self.assertEqual((sender["DisplayName"], sender["PlatformId"], sender["IsVip"]), ("alice", "10", False))

    async def test_a_use_the_town_counted_itself_is_not_counted_twice(self):
        self.add("alice", "10", raid=1)

        def use(*_):
            self.town.scroll_uses.append(self.now)
            return reply("raid_scroll_used")

        self.town.commands["raid_force"] = use
        await self.actions.use_scroll(self.town, RAID)
        self.assertEqual(len(self.town.scroll_uses), 1)

    async def test_refused_keeps_the_scroll_and_asks_nobody_else(self):
        self.add("alice", "10", raid=2)
        self.add("bob", "11", raid=2)
        self.town.commands["raid_force"] = reply("raid_active")
        result = await self.actions.use_scroll(self.town, RAID)
        self.assertResult(result, BLOCKED)
        self.assertEqual(result.message, TEXT["raid_active"])
        self.assertEqual((len(self.town.sent), self.town.shown), (1, []))
        self.assertEqual((self.stock("alice1", "raid"), self.stock("bob1", "raid")), (2, 2))

    async def test_event_already_on_sends_nothing(self):
        self.add("alice", "10", raid=2, dungeon=1)
        self.town.rows["raid"]["started"] = True
        self.town.rows["dungeon"] = {"isgate": True, "gate": {"phase": "Loading"}}
        for kind in (RAID, DUNGEON):
            self.assertResult(await self.actions.use_scroll(self.town, kind), BLOCKED)
        self.assertEqual(self.town.sent, [])

    async def test_nothing_is_sent_to_a_town_that_cannot(self):
        self.add("alice", "10", raid=2)

        async def blocked():
            self.assertResult(await self.actions.use_scroll(self.town, RAID), BLOCKED)

        self.town.restarting = True
        await blocked()
        self.town.restarting = False
        self.manager.town_shutdown.held = {self.town}
        await blocked()
        self.manager.town_shutdown.held = set()
        self.town.sub_event = RFChannelSubEvent.DUNGEON_PREPARE
        await blocked()
        self.town.sub_event = RFChannelSubEvent.NONE
        self.town.answers = False
        await blocked()
        self.town.answers = True
        self.registry.last_round_at = None
        await blocked()
        self.assertEqual(self.town.sent, [])

    async def test_none_left(self):
        self.add("alice", "10")
        self.add("bob", "11", town="2", raid=5)
        self.assertResult(await self.actions.use_scroll(self.town, RAID), NONE_LEFT)

    async def test_none_left_is_only_said_when_it_is_certain(self):
        self.add("alice", "10")
        self.add("bob", "11", read_at=None)
        self.assertResult(await self.actions.use_scroll(self.town, RAID), BLOCKED)
        self.registry._characters.pop("bob1")
        self.add("carol", "12", in_game=False, raid=1)
        self.assertResult(await self.actions.use_scroll(self.town, RAID), BLOCKED)
        self.assertEqual(self.town.sent, [])

    async def test_prefers_those_in_the_game_and_never_asks_the_absent(self):
        self.add("absent", "10", in_game=False, raid=9)
        self.add("maybe", "11", in_game=None, raid=9)
        self.add("here", "12", raid=9)
        self.add("here", "12", index=2, in_game=None, raid=9)  # its account's #1 is playing
        self.town.commands["raid_force"] = reply("raid_scrolls_missing")
        for _ in range(8):
            self.town.sent.clear()
            self.assertResult(await self.new_actions().use_scroll(self.town, RAID), BLOCKED)
            self.assertEqual(self.town.names("raid_force"), ["here", "maybe"])

    async def test_looks_who_is_in_the_game_before_saying_nobody_is(self):
        """After a restart the registry can say for minutes that nobody is in the game."""
        self.add("alice", "10", raid=1, exp=2)
        self.registry.place({"1": set(), "2": set()})
        self.town.commands["raid_force"] = reply("raid_scroll_used")
        self.assertResult(await self.actions.use_scroll(self.town, RAID), USED, 1)
        self.assertEqual(await self.actions.exp_stock(), (2, ""))

        self.registry.track_item_use("alice1", "raid", 0)
        self.add("bob", "11", in_game=False, raid=1)
        result = await self.actions.use_scroll(self.town, RAID)
        self.assertEqual((result.outcome, result.message, result.absent), (BLOCKED, module.ABSENT, True))
        self.town.answers = False
        result = await self.actions.use_scroll(self.town, RAID)
        self.assertEqual((result.outcome, result.message, result.absent), (BLOCKED, module.NO_ANSWER, False))
        self.assertEqual(len(self.town.sent), 1)

    async def test_only_nobody_asked_is_absent(self):
        self.add("alice", "10", raid=1)
        self.town.commands["raid_force"] = reply("not_playing")
        result = await self.actions.use_scroll(self.town, RAID)
        self.assertEqual((result.outcome, result.absent, len(self.town.sent)), (BLOCKED, False, 1))

    async def test_replies_said_when_ravennest_failed_are_unclear(self):
        """The game says the same if the scroll can't be used and if it doesn't know what RavenNest did."""
        self.add("alice", "10", ferry=2, tower=2)
        for kind, command, answer in (
            (FERRY, "ferry_boost", reply("ferry_failed", "Ferry Scroll")), (TOWER, "tower_command", reply("tower_failed")),
        ):
            with self.subTest(kind):
                self.town.commands[command] = answer
                self.assertNotEqual(self.actions._parse(self.town, answer["responses"][0]).key, "")
                result = await self.actions.use_scroll(self.town, kind)
                self.assertResult(result, UNKNOWN)
                self.assertEqual((result.uncertain, len(self.town.names(command))), (1, 1))

        def boosted(*_):
            self.town.rows["ferry"] = {"boost": {"isactive": True, "remainingtime": 300}}
            return reply("ferry_failed", "Ferry Scroll")

        self.town.commands["ferry_boost"] = boosted
        self.assertResult(await self.actions.use_scroll(self.town, FERRY), USED, 1)

    async def test_stale_stock_tries_another(self):
        self.add("alice", "10", raid=2)
        self.add("bob", "11", raid=2)
        self.town.commands["raid_force"] = lambda sender, _content: reply(
            "raid_scrolls_missing" if sender["Username"] == "alice" else "raid_scroll_used")
        with mock.patch.object(module.random, "shuffle", lambda holders: holders.sort(key=lambda h: h[0].login)):
            self.assertResult(await self.actions.use_scroll(self.town, RAID), USED, 1)
            self.assertEqual(self.town.names("raid_force"), ["alice", "bob"])
            self.assertEqual((self.stock("alice1", "raid"), self.stock("bob1", "raid")), (2, 1))
            await self.actions.use_scroll(self.town, RAID)  # alice is asked last from now on
        self.assertEqual(self.town.names("raid_force"), ["alice", "bob", "bob"])
        self.assertEqual(len(self.town.shown), 2)

    async def test_tries_are_bounded(self):
        for n in range(8):
            self.add(f"helper{n}", str(n), raid=1)
        for key in ("raid_scrolls_missing", "not_playing"):
            self.town.sent.clear()
            self.town.commands["raid_force"] = reply(key)
            self.assertResult(await self.new_actions().use_scroll(self.town, RAID), BLOCKED)
            self.assertEqual(len(self.town.sent), module.MAX_SCROLL_TRIES)

    async def test_everyone_says_they_have_none(self):
        self.add("alice", "10", raid=2)
        self.town.commands["raid_force"] = reply("raid_scrolls_missing")
        self.assertResult(await self.actions.use_scroll(self.town, RAID), NONE_LEFT)

    async def test_timeout_is_settled_by_the_event(self):
        for kind, identifier, change in (
            (RAID, "raid_force", {"started": True}), (DUNGEON, "dungeon_force", {"enemies": 4}),
            (RAID, "raid_force", {"count": 99}),
        ):
            with self.subTest(kind=kind, change=change):
                self.town.sent.clear()
                self.town.rows[kind.value] = {"started": False, "count": 3}
                self.add("alice", "10", raid=2, dungeon=2)

                def use(*_, kind=kind, change=change):
                    self.town.rows[kind.value] |= change
                    return TIMEOUT

                self.town.commands[identifier] = use
                result = await self.actions.use_scroll(self.town, kind)
                self.assertResult(result, USED, 1)
                self.assertFalse(result.shown)
                self.assertEqual((len(self.town.sent), self.stock("alice1", kind.value)), (1, 1))

    async def test_game_that_is_silent_while_it_prepares(self):
        self.add("alice", "10", dungeon=2)

        def use(*_):
            self.town.answers = False
            return TIMEOUT

        self.town.commands["dungeon_force"] = use
        answer = self.town.get_one_row

        async def get_one_row(table, **freshness):
            if self.now > NOW + 60:
                self.town.answers = True
                self.town.rows["dungeon"]["count"] = 6
            return await answer(table, **freshness)

        self.town.get_one_row = get_one_row
        self.assertResult(await self.actions.use_scroll(self.town, DUNGEON), USED, 1)

    async def test_unsettled_is_unknown_and_never_sent_again(self):
        for answer in (TIMEOUT, BROKE_OFF, reply("server_error"), reply("something new")):
            for answers in (True, False):
                with self.subTest(answer=answer, answers=answers):
                    self.town.sent.clear()
                    self.town.answers = True
                    self.add("alice", "10", raid=2)
                    self.add("bob", "11", raid=2)

                    def use(*_, answer=answer, answers=answers):
                        self.town.answers = answers
                        return answer

                    self.town.commands["raid_force"] = use
                    started = self.now
                    result = await self.actions.use_scroll(self.town, RAID)
                    self.assertResult(result, UNKNOWN)
                    self.assertEqual((result.uncertain, len(self.town.sent)), (1, 1))
                    self.assertEqual(self.stock("alice1", "raid") + self.stock("bob1", "raid"), 3)
                    self.assertEqual(len(self.town.scroll_uses), 0)
                    self.assertLess(self.now - started, 120)

    async def test_unsent_uses_nothing(self):
        self.add("alice", "10", raid=2)
        unreachable = {"success": False, "error": "Failed to connect to middleman API: Cannot connect to host x:1"}
        for answer in (REFUSED, unreachable):
            self.town.commands["raid_force"] = answer
            self.assertResult(await self.actions.use_scroll(self.town, RAID), BLOCKED)
        self.assertEqual(self.stock("alice1", "raid"), 2)

    async def test_ferry(self):
        self.add("alice", "10", ferry=5)
        self.town.commands["ferry_boost"] = reply("ferry_used", "Ferry Scroll", "5m")
        self.assertResult(await self.actions.use_scroll(self.town, FERRY), USED, 1)
        self.assertEqual(len(self.town.scroll_uses), 0)
        self.town.commands["ferry_boost"] = reply("ferry_full", "1h", "59m", "Ferry Scroll")
        self.assertResult(await self.actions.use_scroll(self.town, FERRY), BLOCKED)

        self.town.rows["ferry"] = {"boost": {"isactive": True, "remainingtime": 100}}

        def extends(*_):
            self.town.rows["ferry"] = {"boost": {"isactive": True, "remainingtime": 380}}
            return TIMEOUT

        self.town.commands["ferry_boost"] = extends
        self.assertResult(await self.actions.use_scroll(self.town, FERRY), USED, 1)
        self.town.commands["ferry_boost"] = TIMEOUT
        self.assertResult(await self.actions.use_scroll(self.town, FERRY), UNKNOWN)
        self.assertEqual(self.stock("alice1", "ferry"), 2)

    def announce(self, who):
        for listener in list(self.town.ravenfall_message_listeners):
            listener(reply("tower_read", who, 3)["responses"][0])

    async def test_tower_scroll_is_announced_not_answered(self):
        self.add("alice", "10", tower=2)

        def use(_sender, content):
            self.assertEqual(content, "scroll")
            self.announce("Alice")
            return TIMEOUT

        self.town.commands["tower_command"] = use
        result = await self.actions.use_scroll(self.town, TOWER)
        self.assertResult(result, USED, 1)
        self.assertTrue(result.shown)
        self.assertTrue(result.message.startswith("Alice reads a Tower Boss Scroll"), result.message)
        self.assertEqual((self.town.shown, self.town.ravenfall_message_listeners), ([], []))
        self.assertEqual(self.stock("alice1", "tower"), 1)

    async def test_tower_scroll_of_someone_else_settles_nothing(self):
        self.add("alice", "10", tower=2)

        def use(*_):
            self.announce("viewer")
            return TIMEOUT

        self.town.commands["tower_command"] = use
        self.assertResult(await self.actions.use_scroll(self.town, TOWER), UNKNOWN)
        self.assertEqual(self.stock("alice1", "tower"), 1)
        self.town.commands["tower_command"] = reply("tower_back")
        self.assertResult(await self.actions.use_scroll(self.town, TOWER), BLOCKED)
        self.assertEqual((self.stock("alice1", "tower"), self.town.ravenfall_message_listeners), (1, []))

    async def test_on_a_hosted_town_the_bot_says_the_reply(self):
        self.town.link.hosted = True
        self.add("alice", "10", raid=1)
        self.town.commands["raid_force"] = reply("raid_scroll_used")
        result = await self.actions.use_scroll(self.town, RAID)
        self.assertResult(result, USED, 1)
        self.assertEqual((result.shown, self.town.shown), (True, []))
        self.assertEqual(self.town.say_game_answer.await_args.args[1], result.message)
        self.town.say_game_answer.return_value = False
        self.add("bob", "11", raid=1)
        self.assertFalse((await self.actions.use_scroll(self.town, RAID)).shown)

    async def test_one_at_a_time_in_a_town(self):
        self.add("alice", "10", raid=3)
        running = most = 0
        wait = self.town.to_game_and_wait

        async def slow(message, timeout=30):
            nonlocal running, most
            running += 1
            most = max(most, running)
            for _ in range(5):
                await asyncio.sleep(0.1)
            running -= 1
            return await wait(message, timeout)

        self.town.link.send_to_game_and_wait = slow
        self.town.commands["raid_force"] = reply("raid_scroll_used")
        results = await asyncio.gather(*(self.actions.use_scroll(self.town, RAID) for _ in range(4)))
        self.assertEqual(most, 1)
        self.assertEqual(sorted(r.outcome.value for r in results), ["none left", "used", "used", "used"])


class Lock(unittest.TestCase):
    def test_works_across_event_loops(self):
        lock, inside, most = _Lock(), 0, 0

        async def work():
            nonlocal inside, most
            for _ in range(3):
                async with lock:
                    inside += 1
                    most = max(most, inside)
                    await asyncio.sleep(0.002)
                    inside -= 1

        threads = [threading.Thread(target=lambda: asyncio.run(work()), daemon=True) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual((inside, most), (0, 1))
        self.assertFalse(any(thread.is_alive() for thread in threads))

    def test_a_holder_whose_loop_is_gone_does_not_keep_it(self):
        lock = _Lock()
        gone = asyncio.new_event_loop()

        async def hold():
            async with lock:
                await asyncio.sleep(60)

        async def take(expected):
            self.assertEqual(await lock.acquire(timeout=0), expected)
            if expected:
                lock.release()

        holder = gone.create_task(hold())
        gone.run_until_complete(asyncio.sleep(0))
        asyncio.run(take(False))
        gone.close()
        asyncio.run(take(True))

        # Cleaning up the lost task later doesn't release it for the next holder
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        self.assertTrue(loop.run_until_complete(lock.acquire()))
        holder.get_coro().close()
        asyncio.run(take(False))
        holder._log_destroy_pending = False


class ExpScrolls(ActionsCase):
    def game(self, town, *, silent=False, stacks=None):
        """Uses up to a helper's stack, as RavenNest does, and raises every town's multiplier."""
        def use(sender, count):
            n = min(count, (stacks or {}).get(sender["Username"], count))
            now = self.town.rows["multiplier"]["multiplier"] + n
            for t in self.manager.channels:
                t.rows["multiplier"] = {"active": True, "multiplier": now}
            if silent:
                return TIMEOUT
            return reply("exp_one", now) if n == 1 else reply("exp_many", n, now)

        town.commands["use_exp_scroll"] = use

    def asked(self, town):
        return [content for identifier, _, content in town.sent if identifier == "use_exp_scroll"]

    async def test_exactly_the_count_across_helpers_and_towns(self):
        self.add("alice", "10", exp=3)
        self.add("bob", "11", exp=1)
        self.add("carol", "12", town="2", exp=50)
        self.game(self.town)
        self.game(self.other)
        result = await self.actions.use_exp_scrolls(self.town, 10)
        self.assertResult(result, USED, 10)
        self.assertEqual(result.message, "Used 10 exp scrolls. The multiplier is now at 11.")
        self.assertEqual((sorted(self.asked(self.town)), self.asked(self.other)), ([1, 3], [6]))
        self.assertEqual([self.stock(c, "exp") for c in ("alice1", "bob1", "carol1")], [0, 0, 44])

    async def test_the_asking_town_goes_first(self):
        self.add("alice", "10", exp=3)
        self.add("carol", "12", town="2", exp=5)
        self.game(self.other)
        self.assertResult(await self.actions.use_exp_scrolls(self.other, 2), USED, 2)
        self.assertEqual(self.town.sent, [])

    async def test_towns_of_multichat_are_left_alone(self):
        self.add("alice", "10", exp=3)
        self.town.helper_commands = "multichat"
        self.assertResult(await self.actions.use_exp_scrolls(self.other, 2), NONE_LEFT)
        self.other.helper_commands = "multichat"
        self.assertResult(await self.actions.use_exp_scrolls(self.other, 2), BLOCKED)
        self.assertEqual(self.town.sent, [])

    async def test_fewer_than_asked(self):
        self.add("alice", "10", exp=3)
        self.game(self.town)
        self.assertResult(await self.actions.use_exp_scrolls(self.town, 5), NONE_LEFT, 3)

    async def test_a_town_that_does_not_answer_is_not_nothing(self):
        self.add("alice", "10", exp=3)
        self.add("carol", "12", town="2", exp=5)
        self.game(self.town)
        self.other.answers = False
        self.assertResult(await self.actions.use_exp_scrolls(self.town, 5), BLOCKED, 3)

    async def test_smaller_stack_in_the_game_goes_on_with_others(self):
        self.add("alice", "10", exp=5)
        self.add("bob", "11", exp=5)
        self.game(self.town, stacks={"alice": 1, "bob": 2})
        self.assertResult(await self.actions.use_exp_scrolls(self.town, 5), BLOCKED, 3)

    async def test_timeout_settled_by_the_multiplier_goes_on(self):
        self.add("alice", "10", exp=3)
        self.add("bob", "11", exp=3)
        self.game(self.town, silent=True)
        self.assertResult(await self.actions.use_exp_scrolls(self.town, 5), USED, 5)
        self.assertEqual(sorted(self.asked(self.town)), [2, 3])

    async def test_unsettled_timeout_stops(self):
        self.add("alice", "10", exp=3)
        self.add("bob", "11", exp=3)
        for answer in (TIMEOUT, BROKE_OFF, reply("exp_error")):
            self.town.sent.clear()
            self.town.commands["use_exp_scroll"] = answer
            result = await self.actions.use_exp_scrolls(self.town, 1)
            self.assertResult(result, UNKNOWN)
            self.assertEqual((result.uncertain, len(self.town.sent)), (1, 1))
        self.assertEqual(self.stock("alice1", "exp") + self.stock("bob1", "exp"), 3)

    async def test_partly_raised_multiplier_is_unknown(self):
        self.add("alice", "10", exp=5)

        def use(*_):
            self.town.rows["multiplier"] = {"active": True, "multiplier": 3}  # someone else's two
            return TIMEOUT

        self.town.commands["use_exp_scroll"] = use
        result = await self.actions.use_exp_scrolls(self.town, 5)
        self.assertResult(result, UNKNOWN)
        self.assertEqual(result.uncertain, 5)

    async def test_maximum(self):
        self.add("alice", "10", exp=50)
        self.town.rows["multiplier"] = {"active": True, "multiplier": 100}
        self.assertResult(await self.actions.use_exp_scrolls(self.town, 5), BLOCKED)
        self.assertEqual(self.town.sent, [])

        self.town.rows["multiplier"] = {"active": True, "multiplier": 97}
        self.game(self.town)
        result = await self.actions.use_exp_scrolls(self.town, 5)
        self.assertResult(result, BLOCKED, 3)
        self.assertIn("maximum multiplier", result.message)
        self.assertEqual(self.asked(self.town), [3])

    async def test_maxed_reply_after_the_scrolls_were_used(self):
        self.add("alice", "10", exp=50)
        self.town.rows["multiplier"] = {"active": True, "multiplier": 97}

        def use(*_):
            self.town.rows["multiplier"] = {"active": True, "multiplier": 100}
            return reply("exp_maxed")

        self.town.commands["use_exp_scroll"] = use
        self.assertResult(await self.actions.use_exp_scrolls(self.town, 3), USED, 3)
        self.assertEqual(self.stock("alice1", "exp"), 47)

    async def test_maxed_reply_with_nothing_used(self):
        self.add("alice", "10", exp=50)
        self.town.rows["multiplier"] = {"active": True, "multiplier": 50}  # a session with a limit of its own
        self.town.commands["use_exp_scroll"] = reply("exp_maxed")
        self.assertResult(await self.actions.use_exp_scrolls(self.town, 3), BLOCKED)
        self.assertEqual((self.stock("alice1", "exp"), len(self.town.sent)), (50, 1))

    async def test_refusals_are_bounded(self):
        for n in range(9):
            self.add(f"helper{n}", str(n), exp=1)
        self.town.commands["use_exp_scroll"] = reply("exp_none")
        self.assertResult(await self.actions.use_exp_scrolls(self.town, 3), BLOCKED)
        self.assertEqual(len(self.town.sent), module.MAX_SCROLL_TRIES)

    async def test_through_use_scroll(self):
        self.add("alice", "10", exp=2)
        self.game(self.town)
        self.assertResult(await self.actions.use_scroll(self.town, ScrollKind.EXP), USED, 1)


class JoinAndLeave(ActionsCase):
    async def test_join(self):
        char = self.add("alice", "10", index=2, in_game=False)
        result = await self.actions.join(char)
        self.assertTrue(result.ok, result)
        identifier, sender, content = self.town.sent[0]
        self.assertEqual((identifier, content), ("join", {}))
        self.assertEqual(
            [sender[k] for k in ("Username", "Platform", "PlatformId", "Identifier", "Id", "CharacterId")],
            ["alice", "twitch", "10", "2", NO_ID, NO_ID])

    async def test_join_needs_what_ravennest_said(self):
        for char in (
            self.add("alice", "10", in_game=False, read_at=None),
            self.add("no name", "11", in_game=False),
            self.add("bob", "", in_game=False),
        ):
            self.assertFalse((await self.actions.join(char)).ok)
        self.assertEqual(self.town.sent, [])

    async def test_join_uses_the_registrys_current_name(self):
        old = self.add("alice", "10", in_game=False)
        self.registry._characters["alice1"] = replace(old, login="renamed")
        self.town.commands["join"] = lambda *_: self.town.players.update(alice1=player("alice1", "renamed"))
        self.assertTrue((await self.actions.join(old)).ok)
        self.assertEqual(self.town.names("join"), ["renamed"])

    async def test_an_old_read_is_repeated_before_a_join(self):
        """RavenNest creates a character for a join with a number that the account doesn't have."""
        char = self.add("alice", "10", index=2, in_game=False)
        self.assertTrue((await self.actions.join(char)).ok)
        self.assertEqual(self.reads, [])  # read just now
        for says, problem in (
            (AccountRead(errors=["down"]), module.UNREAD),
            (AccountRead(), module.UNREAD),
            (AccountRead([replace(char, char_id="alice1", index=1)]), "doesn't have it"),
        ):
            self.town.players.clear()
            self.town.sent.clear()
            self.now += module.JOIN_READ_MAX_AGE + 1
            self.ravennest["10"] = says
            result = await self.actions.join(char)
            self.assertFalse(result.ok)
            self.assertIn(problem, result.message)
            self.assertEqual(self.town.sent, [])
        # It has another number and name now
        self.ravennest["10"] = AccountRead([replace(char, index=1, login="renamed", read_at=self.now)])
        self.town.commands["join"] = lambda *_: self.town.players.update(alice2=player("alice2", "renamed"))
        self.assertTrue((await self.actions.join(char)).ok)
        self.assertEqual([(s["Username"], s["Identifier"]) for _, s, _ in self.town.sent], [("renamed", "1")])

    async def test_joins_stop_when_ravennest_does_not_answer(self):
        for n in range(6):
            self.add(f"helper{n}", str(n), in_game=False)
            self.ravennest[str(n)] = AccountRead(errors=["down"])
        self.now += 3600
        self.assertEqual((await self.actions.join_all(self.town)).message, "0 helpers joined. 6 didn't.")
        self.assertEqual((len(self.reads), self.town.sent), (module.JOIN_READ_FAILURES, []))

    async def test_only_one_character_of_an_account_joins(self):
        old = self.add("alice", "10", in_game=False)
        new = self.add("alice", "10", index=2, in_game=False)
        for char, day in (old, 1), (new, 2):
            self.registry._characters[char.char_id] = replace(char, town_seen_at=datetime(2026, 1, day))
        self.town.commands["join"] = {"success": True}  # it doesn't show yet
        problems = await self.actions._put_in(self.town, [new, old])
        self.assertIn("is joining", problems["alice1"])
        self.assertEqual([s["Identifier"] for _, s, _ in self.town.sent], ["2"])

        self.town.sent.clear()
        self.town.commands["join"] = self.town.joins
        self.assertEqual((await self.actions.join_all(self.town)).message, "1 helper joined.")
        self.assertEqual([s["Identifier"] for _, s, _ in self.town.sent], ["2"])
        self.assertEqual((await self.actions.join_all(self.town)).message, "0 helpers joined.")

    async def test_join_where_its_account_already_is(self):
        self.assertTrue((await self.actions.join(self.add("alice", "10"))).ok)
        self.assertFalse((await self.actions.join(self.add("alice", "10", index=2, in_game=False))).ok)
        self.assertEqual(self.town.sent, [])

    async def test_join_another_town(self):
        char = self.add("alice", "10")
        self.assertTrue((await self.actions.join(char, self.other)).ok)
        self.assertEqual((self.town.sent, self.other.names("join")), ([], ["alice"]))

    async def test_unconfirmed_join(self):
        char = self.add("alice", "10", in_game=False)
        self.town.commands["join"] = {"success": True}
        self.assertFalse((await self.actions.join(char)).ok)
        self.assertEqual(len(self.town.sent), 1)

    async def test_join_on_a_kick_town_keeps_the_twitch_id(self):
        """Through the real link: a join keeps its ids, and nothing else does."""
        char = self.add("alice", "10", in_game=False)
        self.town.link = TownLink("rf_kick", "hosted", ("kick",), "http://new:7111")
        sent = []

        async def send(connection_id, message, **options):
            data = json.loads(message)
            sent.append((connection_id, data, options))
            if data["Identifier"] == "join":
                self.town.players["alice1"] = player("alice1", "alice")
            else:
                self.town.players.clear()
            return {"success": True}

        with mock.patch.object(middleman, "send_to_client", send):
            self.assertTrue((await self.actions.join(char)).ok)
            self.assertTrue((await self.actions.leave(char)).ok)
        (connection, join, options), (_, leave, _) = sent
        self.assertEqual((connection, options), ("rf_kick", {"drop_replies": True, "api_url": "http://new:7111"}))
        self.assertEqual(
            [join["Sender"][k] for k in ("Username", "Platform", "PlatformId", "Identifier")],
            ["alice", "twitch", "10", "1"])
        self.assertEqual(
            [leave["Sender"][k] for k in ("Username", "Platform", "PlatformId")], ["alice", None, None])

    async def test_leave(self):
        char = self.add("alice", "10")
        self.assertTrue((await self.actions.leave(char)).ok)
        self.assertEqual(self.town.players, {})
        self.assertEqual(await self.leavers(), [])  # it was told to, so it stays out

    async def test_leave_of_one_that_waits_to_be_put_back(self):
        char = self.add("alice", "10")
        await self.actions.leave_random(self.town)
        await self.actions.leave(char)
        self.assertEqual(await self.leavers(), [])

    async def test_leave_never_takes_out_another_character_of_the_account(self):
        self.add("alice", "10")
        second = self.add("alice", "10", index=2, in_game=False)
        self.assertFalse((await self.actions.leave(second)).ok)
        self.assertEqual(self.town.sent, [])

    async def test_join_all(self):
        self.add("alice", "10")
        self.add("bob", "11", in_game=False)
        self.add("carol", "12", in_game=None)
        self.add("special", "13", in_game=False, never_random=True)
        self.add("dave", "14", town="2", in_game=False)
        result = await self.actions.join_all(self.town)
        self.assertEqual((result.ok, result.message), (True, "2 helpers joined."))
        self.assertEqual(self.town.names("join"), ["bob", "carol"])
        self.town.commands["join"] = {"success": True}
        self.town.players.pop("bob1")
        self.assertEqual((await self.actions.join_all(self.town)).message, "0 helpers joined. 1 didn't.")


class Relog(ActionsCase):
    async def test_relog(self):
        self.add("alice", "10", index=3)
        result = await self.actions.relog_random(self.town)
        self.assertEqual((result.ok, result.message), (True, "alice #3 left and rejoined."))
        self.assertEqual([s[0] for s in self.town.sent], ["leave", "join"])
        self.assertEqual(await self.leavers(), [])

    async def test_saved_before_it_leaves(self):
        self.add("alice", "10")
        at_leave = []

        async def watching(message):
            if json.loads(message)["Identifier"] == "leave":
                at_leave.extend(row.char_id for row in await self.leavers())
            return await self.town.to_game(message)

        self.town.link.send_to_game = watching
        await self.actions.relog_random(self.town)
        self.assertEqual(at_leave, ["alice1"])

    async def test_nobody_leaves_if_it_cannot_be_saved(self):
        self.add("alice", "10")
        with mock.patch.object(module, "save_helper_leaver", mock.AsyncMock(side_effect=OSError("disk full"))):
            self.assertFalse((await self.actions.relog_random(self.town)).ok)
        self.assertEqual(self.town.sent, [])

    async def test_nobody_leaves_that_could_not_come_back(self):
        self.add("alice", "10")
        self.now += 3600
        self.ravennest["10"] = AccountRead(errors=["down"])
        self.assertFalse((await self.actions.relog_random(self.town)).ok)
        self.assertEqual((self.town.sent, await self.leavers()), ([], []))

    async def test_who_may_leave(self):
        self.add("special", "10", never_random=True)
        self.add("potatbotat", "11")
        self.add("unread", "12", read_at=None)
        self.add("idle", "13", row={"training": "None"})
        self.add("sailor", "14", row={"training": "Sailing"})
        for n, column in enumerate(module.BUSY):
            self.add(f"busy{n}", f"2{n}", row={column: True})
        self.assertFalse((await self.actions.relog_random(self.town)).ok)
        self.add("owner", "99")
        self.assertFalse((await self.actions.leave_random(self.town)).ok)
        self.assertEqual(self.town.sent, [])
        self.assertTrue((await self.actions.relog_random(self.town)).ok)

    async def test_failed_rejoin_is_restored_later(self):
        self.add("alice", "10")
        self.town.commands["join"] = {"success": True}
        self.assertFalse((await self.actions.relog_random(self.town)).ok)
        self.assertEqual(len(self.town.names("join")), module.RELOG_JOINS)
        self.assertEqual([(r.char_id, r.reason) for r in await self.leavers()], [("alice1", RELOG)])

        self.town.commands["join"] = self.town.joins
        self.now += 120
        self.assertEqual((await self.new_actions().restore_leavers()).message, "1 helper rejoined.")
        self.assertIn("alice1", self.town.players)
        self.assertEqual(await self.leavers(), [])

    async def test_a_restart_in_the_middle(self):
        self.add("alice", "10")

        def leave(*args):
            self.town.leaves(*args)
            self.town.restarting = True

        self.town.commands["leave"] = leave
        self.assertFalse((await self.actions.relog_random(self.town)).ok)
        self.assertEqual((self.town.names("join"), len(await self.leavers())), ([], 1))
        self.town.restarting = False
        self.assertTrue((await self.actions.undo_leaves(self.town)).ok)
        self.assertIn("alice1", self.town.players)

    async def test_leave_that_does_not_show(self):
        self.add("alice", "10")
        self.town.commands["leave"] = {"success": True}
        self.assertFalse((await self.actions.relog_random(self.town)).ok)
        self.assertEqual(self.town.names("join"), [])
        self.assertEqual(len(await self.leavers()), 1)  # it could still leave
        self.now += 120
        await self.actions.restore_leavers()
        self.assertEqual((self.town.names("join"), await self.leavers()), ([], []))

    async def test_unsent_leave_is_forgotten(self):
        self.add("alice", "10")
        self.town.commands["leave"] = REFUSED
        self.assertFalse((await self.actions.relog_random(self.town)).ok)
        self.assertEqual(await self.leavers(), [])


class Restarts(ActionsCase):
    async def test_leave_and_undo(self):
        self.add("alice", "10")
        self.assertTrue((await self.actions.leave_random(self.town)).ok)
        self.assertEqual([r.reason for r in await self.leavers()], [RESTART])
        await self.actions.restore_leavers()  # not before the restart
        self.assertEqual(self.town.names("join"), [])
        result = await self.actions.undo_leaves(self.town)
        self.assertEqual((result.ok, result.message), (True, "1 helper rejoined."))
        self.assertEqual(await self.leavers(), [])
        self.assertTrue((await self.actions.undo_leaves(self.town)).ok)
        self.assertEqual(self.town.names("join"), ["alice"])

    async def test_undo_waits_for_the_accounts(self):
        self.add("alice", "10")
        await self.actions.leave_random(self.town)
        characters, self.registry._characters = self.registry._characters, {}
        self.registry.loaded = False
        self.assertFalse((await self.actions.undo_leaves(self.town)).ok)
        self.assertEqual(len(await self.leavers()), 1)
        self.registry._characters, self.registry.loaded = characters, True
        self.assertTrue((await self.actions.undo_leaves(self.town)).ok)
        self.assertIn("alice1", self.town.players)

    async def test_undo_only_touches_its_town(self):
        self.add("alice", "10")
        await self.actions.leave_random(self.town)
        await self.actions.undo_leaves(self.other)
        self.assertEqual(self.other.sent, [])
        self.assertEqual(len(await self.leavers()), 1)

    async def test_failed_undo_is_restored(self):
        self.add("alice", "10")
        await self.actions.leave_random(self.town)
        self.town.commands["join"] = {"success": True}
        self.assertFalse((await self.actions.undo_leaves(self.town)).ok)
        self.town.commands["join"] = self.town.joins
        self.now += 60
        await self.actions.restore_leavers()
        self.assertIn("alice1", self.town.players)

    async def test_a_restart_does_not_wait_long_for_a_relog(self):
        self.add("alice", "10")
        with mock.patch.object(module, "REPLY_TIMEOUT", 0):
            async with self.actions._lock("members", "1"):
                self.assertFalse((await self.actions.leave_random(self.town)).ok)
        self.assertEqual(self.town.sent, [])


class Restore(ActionsCase):
    async def left_out(self):
        """A helper that left and whose rejoin never came."""
        self.add("alice", "10")
        await self.actions.leave_random(self.town)
        self.registry.place({"1": set(), "2": set()})
        self.town.sent.clear()
        self.now += 600

    async def restored(self) -> bool:
        await self.actions.restore_leavers()
        return bool(self.town.names("join"))

    async def test_puts_it_back(self):
        await self.left_out()
        self.assertTrue(await self.restored())
        self.assertEqual(await self.leavers(), [])

    async def test_not_if_moved_to_another_town(self):
        await self.left_out()
        self.registry.place({"1": set(), "2": {"alice1"}})
        self.assertFalse(await self.restored())
        self.assertEqual(await self.leavers(), [])

    async def test_not_if_another_towns_game_shows_it_first(self):
        await self.left_out()
        self.other.players["alice1"] = player("alice1", "alice")
        self.assertFalse(await self.restored())
        self.assertEqual(await self.leavers(), [])

    async def test_not_if_no_longer_a_helper(self):
        await self.left_out()
        self.registry._characters.clear()
        self.assertFalse(await self.restored())
        self.assertEqual(await self.leavers(), [])

    async def test_waits_for_the_town_and_the_account(self):
        await self.left_out()
        char = self.registry._characters["alice1"]
        self.town.restarting = True
        self.assertFalse(await self.restored())
        self.town.restarting = False
        async with self.town.channel_post_restart_lock:
            self.assertFalse(await self.restored())
        self.town.answers = False
        self.assertFalse(await self.restored())
        self.town.answers = True
        self.registry._characters["alice1"] = replace(char, read_at=None)
        self.assertFalse(await self.restored())
        self.registry.loaded = False
        self.assertFalse(await self.restored())
        self.registry.loaded = True
        self.assertEqual([r.tries for r in await self.leavers()], [0])
        self.registry._characters["alice1"] = char
        self.assertTrue(await self.restored())

    async def test_a_failed_read_is_not_one_of_the_tries(self):
        await self.left_out()
        self.ravennest["10"] = AccountRead(errors=["down"])
        for _ in range(RESTORE_TRIES + 1):
            self.assertFalse(await self.restored())
            self.now += 120
        self.assertEqual([r.tries for r in await self.leavers()], [0])
        self.ravennest.clear()
        self.assertTrue(await self.restored())

    async def test_gives_up_in_the_end(self):
        await self.left_out()
        self.town.commands["join"] = {"success": True}
        waits = []
        while rows := await self.leavers():
            self.assertLessEqual(len(waits), RESTORE_TRIES)
            await self.actions.restore_leavers()
            waits += [row.next_try_at - self.actions._now() for row in await self.leavers()]
            await self.actions.restore_leavers()  # nothing before it's due
            self.now += 3600
        self.assertEqual(rows, [])
        self.assertEqual(len(self.town.sent), RESTORE_TRIES)
        self.assertEqual(waits, sorted(waits))
        self.assertGreater(waits[4], timedelta(minutes=10))


class WholeTown(ActionsCase):
    async def test_sail_all(self):
        self.add("alice", "10", row={"training": "None"})
        self.add("bob", "11", row={"training": "None", "resting": True})
        self.add("carol", "12")
        self.add("dave", "13", row={"training": "None", "sailing": True})
        self.add("erin", "14", row={"training": "None", "intower": True})
        result = await self.actions.sail_all(self.town)
        self.assertEqual((result.ok, result.message), (True, "2 helpers sent sailing."))
        self.assertEqual(
            [(identifier, sender["Username"]) for identifier, sender, _ in self.town.sent],
            [("ferry_enter", "alice"), ("onsen_leave", "bob"), ("ferry_enter", "bob")])

    async def test_raid_all(self):
        self.add("alice", "10", row={"training": "Health"})
        self.add("bob", "11", row={"training": "All", "autojoin": {"raid": -1}})
        self.add("carol", "12")
        self.assertEqual((await self.actions.raid_all(self.town)).message, "1 helper set to auto raid.")
        self.assertEqual([(s[0], s[1]["Username"], s[2]) for s in self.town.sent], [("raid_auto", "alice", "on")])

    async def test_nothing_without_the_game(self):
        char = self.add("alice", "10", row={"training": "None"})
        self.town.answers = False
        for action in (
            self.actions.sail_all, self.actions.raid_all, self.actions.join_all, self.actions.relog_random,
            self.actions.leave_random, self.actions.ask_multiplier,
        ):
            self.assertFalse((await action(self.town)).ok, action)
        self.assertFalse((await self.actions.join(char)).ok)
        self.assertFalse((await self.actions.leave(char)).ok)
        self.assertEqual(self.town.sent, [])


class Say(ActionsCase):
    async def test_a_command(self):
        self.add("alice", "10")
        self.town.commands["task"] = reply("something said")
        result = await self.actions.say(self.town, "!train fishing", "Alice")
        self.assertEqual((result.ok, result.message, result.shown), (True, "something said", True))
        identifier, sender, content = self.town.sent[0]
        self.assertEqual((identifier, sender["PlatformId"], content["Task"]), ("task", "10", "Fishing"))
        self.assertFalse(sender["IsModerator"])

    async def test_ask_multiplier(self):
        self.add("special", "9", never_random=True)
        self.add("zoe", "10")
        self.town.ravenbot_prefixes = ("%",)
        self.town.commands["multiplier"] = reply("something said")
        self.assertTrue((await self.actions.ask_multiplier(self.town)).ok)
        self.assertEqual(self.town.names("multiplier"), ["zoe"])

    async def test_refusals(self):
        self.add("alice", "10")
        self.add("bob", "11", town="2")
        self.town.players["viewer1"] = player("viewer1", "viewer")
        for text, login in (
            ("!leave", None), ("!join", None), ("hello chat", None), ("!nonsense", None), ("", None),
            ("!multiplier", "bob"), ("!multiplier", "viewer"), ("!gift viewer coins 5", "alice"),
        ):
            result = await self.actions.say(self.town, text, login)
            self.assertFalse(result.ok, text)
            self.assertTrue(result.message, text)
        self.assertEqual(self.town.sent, [])

    async def test_a_gift_on_another_loop_does_not_raise(self):
        self.add("alice", "10")
        lock, other = asyncio.Lock(), asyncio.new_event_loop()
        self.addCleanup(other.close)
        await lock.acquire()
        lock._loop = other  # as when someone on another loop has waited for it
        command = SimpleNamespace(identifier="gift_item", content="", sender_name=None)
        with mock.patch.object(module, "gift_lock", return_value=lock), \
                mock.patch.object(module, "translate", return_value=command):
            result = await self.actions.say(self.town, "!gift owner coal")
            self.assertEqual((result.ok, self.town.sent), (False, []))
            self.assertIn("Try again", result.message)
            lock.release()
            self.town.commands["gift_item"] = reply("something said")
            self.assertTrue((await self.actions.say(self.town, "!gift owner coal")).ok)
        self.assertFalse(lock.locked())

    async def test_no_answer(self):
        self.add("alice", "10")
        self.assertFalse((await self.actions.say(self.town, "!multiplier")).ok)
        self.assertEqual(len(self.town.sent), 1)
        self.assertTrue((await self.actions.say(self.town, "!big")).ok)  # the game is silent when it works


if __name__ == "__main__":
    unittest.main()
