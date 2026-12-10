"""The ravenhelper-bot character commands, ported to the `?` prefix.

``tests/test_helper_characters.py`` covers the happy path and the error or
empty path of every command. The characters are real ``ravenpy.Character``
objects built from a payload shaped like RavenNest's JSON, so ``get_skill``,
``training_stats`` and the equipment parsing all run as they do in production.
The RavenNest client and Twitch are faked; nothing touches the network.
"""

from __future__ import annotations

import inspect
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import ravenpy
from async_case import AsyncTestCase

from bot.cogs.helper.characters import HelperCharactersCog
from bot.cogs.helper.character_format import (
    character_recommendation,
    character_summary,
)
from bot.commands.cog import Cog
from bot.commands.decorators import command
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import Dispatcher, Prefixes
from bot.commands.event_manager import EventManager
from bot.commands.events import CommandEvent, MessageEvent
from bot.commands.global_context import GlobalContext
from utils.charutils import get_characters
from utils.helper_utils import clear_item_split_query, clear_user_cache


# ---------------------------------------------------------------------------
# Fake Twitch and RavenNest


class FakeTwitch:
    """``get_users`` as an async generator, answering only what was asked."""

    def __init__(self, users=()):
        self.users = list(users)
        self.calls = []

    def _matching(self, user_ids, logins):
        if user_ids:
            return [u for u in self.users if str(u.id) in {str(i) for i in user_ids}]
        if logins:
            return [u for u in self.users if u.login in {x.lower() for x in logins}]
        return list(self.users)

    def get_users(self, *, user_ids=None, logins=None):
        self.calls.append({"user_ids": user_ids, "logins": logins})
        matches = self._matching(user_ids, logins)

        async def gen():
            for user in matches:
                yield user

        return gen()


class FakeRavenNest:
    """``get_character`` answering from ``{(user_id, index): Character}``."""

    def __init__(self, characters_by_user=None):
        self.characters_by_user = characters_by_user or {}
        self.calls = []

    async def get_character(self, user_id, character_id=1):
        self.calls.append((str(user_id), str(character_id)))
        return self.characters_by_user.get((str(user_id), str(character_id)))


# ---------------------------------------------------------------------------
# Character payloads


def _payload(
    name="Main",
    index=0,
    coins=100,
    skills=None,
    state_extra=None,
    items=None,
    effects=None,
    user="someone",
    user_id="10",
    clan=None,
    clan_role=None,
):
    """A RavenNest character payload, in the JSON shape the API returns."""
    skill_defaults = {
        "attack": (100, 30), "defense": (100, 10), "strength": (100, 30),
        "health": (100, 30), "woodcutting": (10, 5), "fishing": (10, 5),
        "mining": (10, 5), "crafting": (10, 5), "cooking": (10, 5),
        "farming": (10, 5), "slayer": (10, 5), "magic": (10, 5),
        "ranged": (10, 5), "sailing": (10, 5), "healing": (10, 5),
        "gathering": (10, 5), "alchemy": (10, 5), "taming": (10, 5),
    }
    skills = skills or {}
    skill_data = {}
    for skill, (exp, level) in skill_defaults.items():
        exp, level = skills.get(skill, (exp, level))
        skill_data[skill] = exp
        skill_data[f"{skill}Level"] = level

    state = {
        "health": 100, "inRaid": False, "inArena": False, "inDungeon": False,
        "inOnsen": False, "joinedDungeon": False, "expPerHour": 1000,
        "island": "Ironhill", "destination": "None",
        "estimatedTimeForLevelUp": "1970-01-01T00:00:00.000Z",
        "x": 0, "y": 0, "z": 0, "restedTime": "0", "isCaptain": False,
        "autoJoinDungeonCounter": 0, "autoJoinRaidCounter": 0,
        "isAutoResting": False, "autoRestStart": 0, "autoRestTarget": 120,
        "dungeonCombatStyle": None, "raidCombatStyle": None,
        "task": "Fighting", "taskArgument": "Strength",
    }
    state.update(state_extra or {})
    return {
        "id": f"char-{name}",
        "userId": user_id,
        "userName": user,
        "twitch": {"platformId": user_id},
        "identifier": name,
        "characterIndex": index,
        "patreonTier": 0,
        "isHiddenInHighscore": False,
        "resources": {"coins": coins},
        "isAdmin": False,
        "isModerator": False,
        "isRejoin": False,
        "clan": clan,
        "clanRole": clan_role,
        "skills": skill_data,
        "state": state,
        "inventoryItems": items or [],
        "statusEffects": effects or [],
    }


def make_char(**kwargs):
    return ravenpy.Character(_payload(**kwargs))


def make_item(item_name, amount=1, equipped=False):
    item = ravenpy.get_item(item_name)
    assert item is not None, item_name
    return {
        "itemId": item.id,
        "amount": amount,
        "equipped": equipped,
        "soulbound": False,
        "enchantment": "",
    }


def status_effect(effect=ravenpy.Effects.Strength, amount=0.5, time_left=90):
    return {
        "type": effect.value,
        "amount": amount,
        "duration": 120,
        "timeLeft": time_left,
        "startUtc": "2020-01-01T00:00:00.000Z",
        "expiresUtc": "2020-01-01T00:02:00.000Z",
    }


def future_iso(seconds=3600):
    return (
        datetime.now(timezone.utc) + timedelta(seconds=seconds)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")


# ---------------------------------------------------------------------------
# Command harness


def make_message(author_id="10"):
    return MessageEvent(
        data={},
        text="?test",
        id="message",
        author_login="someone",
        author_name="someone",
        author_id=author_id,
        author_roles=set(),
        room_name="room",
        room_id="room",
        room_capabilities=None,
        bot_user_login="bot",
        bot_user_name="bot",
        bot_user_id="bot",
    )


class CommandHarness(AsyncTestCase):
    """Builds a cog, a fake RavenNest, and invokes commands directly."""

    def setUp(self):
        get_characters.cache_clear()
        clear_user_cache()
        clear_item_split_query()

    def tearDown(self):
        get_characters.cache_clear()
        clear_user_cache()
        clear_item_split_query()

    def build(self, chars_by_user=None, twitch_users=()):
        self.rfapi = FakeRavenNest(chars_by_user)
        self.twitch = FakeTwitch(twitch_users)
        g_ctx = GlobalContext()
        g_ctx.ravennest = self.rfapi
        g_ctx.bot_twitch = self.twitch
        manager = EventManager(g_ctx)
        manager.add_dispatcher(CommandDispatcher(prefix="?", dispatcher_id=Dispatcher.HelperCommand))
        self.cog = HelperCharactersCog(manager)
        return self.cog

    async def call(self, method_name, *words, prefix="?", author_id="10"):
        message = make_message(author_id)
        message.bot_twitch = self.twitch
        message.send = mock.AsyncMock()
        ctx = CommandEvent(
            message=message,
            prefix=prefix,
            invoked_with=method_name,
            parsed_args=None,
            parameters_text="",
        )
        method = getattr(self.cog, method_name)
        # Most commands take their arguments as one greedy string; recsymbols
        # takes none.
        params = [
            name for name in inspect.signature(method).parameters
            if name != "ctx"
        ]
        if params:
            await method(ctx, " ".join(str(w) for w in words))
        else:
            await method(ctx)
        return [c.args[0] for c in message.send.await_args_list], message.send

    def single_user(self, char, user_id="10", login="someone"):
        """A RavenNest with one user's characters plus the matching Twitch user."""
        self.build(
            {(str(user_id), str(char.index)): char},
            [SimpleNamespace(id=str(user_id), login=login)],
        )
        return self.cog


# ---------------------------------------------------------------------------
# Registration


class RegistrationTest(AsyncTestCase):
    async def asyncSetUp(self):
        self.g_ctx = GlobalContext()
        self.manager = EventManager(self.g_ctx)
        self.bot_d = CommandDispatcher(prefix="!", dispatcher_id=Dispatcher.Command)
        self.helper_d = CommandDispatcher(prefix="?", dispatcher_id=Dispatcher.HelperCommand)
        self.manager.add_dispatcher(self.bot_d)
        self.manager.add_dispatcher(self.helper_d)
        await self.manager.add_cog(HelperCharactersCog)

    async def test_every_command_answers_on_the_helper_prefix_only(self):
        self.assertEqual(HelperCharactersCog.default_dispatchers, Prefixes.HELPER)
        expected = {
            "character", "recommend", "recsymbols", "inspect", "resources",
            "training", "where", "auto", "status", "rested", "desync", "stats",
            "items",
        }
        self.assertEqual(set(self.helper_d.listeners), expected)
        self.assertEqual(self.bot_d.listeners, {})
        cog = self.manager.cogs["HelperCharactersCog"]
        for listener in cog.listeners:
            self.assertEqual(listener.expected_dispatchers, (Dispatcher.HelperCommand,))

    async def test_aliases_match_the_helper(self):
        expected = {
            "char": "character", "chars": "character", "characters": "character",
            "rec": "recommend", "insp": "inspect",
            "res": "resources", "coins": "resources", "coin": "resources",
            "island": "where", "effects": "status",
            "lastupdate": "desync", "lastupdated?": "desync",
            "charitem": "items", "count": "items",
        }
        for alias, name in expected.items():
            self.assertIs(
                self.helper_d.listeners_and_aliases[alias],
                self.helper_d.listeners[name],
            )

    async def test_the_two_prefix_character_commands_do_not_clash(self):
        """`!character` lives in InfoCog; this one only takes `?`."""

        class BotCharacterCog(Cog):
            @command(name="character")
            async def character(self, ctx: CommandEvent):
                pass

        await self.manager.add_cog(BotCharacterCog)
        self.assertIn("character", self.bot_d.listeners)
        self.assertIn("character", self.helper_d.listeners)


# ---------------------------------------------------------------------------
# character_format


class CharacterFormatTest(unittest.TestCase):
    """The two pure builders `characters.py` keeps its commands thin around."""

    def test_summary_names_the_skill_and_island(self):
        out = character_summary(make_char(), is_single_char=True)
        self.assertIn("Main (1, Lv26)", out)
        self.assertIn("training strength", out)
        self.assertIn("at Ironhill", out)

    def test_summary_flags_offline(self):
        char = make_char(state_extra={"estimatedTimeForLevelUp": "1970-01-01T00:00:00.000Z"})
        self.assertIn("OFFLINE,", character_summary(char, is_single_char=True))

    def test_summary_in_a_dungeon_says_so(self):
        char = make_char(state_extra={"inDungeon": True})
        self.assertIn("in a dungeon", character_summary(char, is_single_char=False))

    def test_recommendation_returns_advice_and_armor(self):
        recs, has_armor = character_recommendation(make_char())
        self.assertIn("[Strength]", recs)
        self.assertIn("Sail to", recs)
        self.assertTrue(has_armor)

    def test_recommendation_keeps_combat_on_the_skills_island(self):
        # Strength 60 belongs on Away; combat level ~460 would be Heim.
        skills = {"strength": (100, 60), "attack": (100, 600),
                  "defense": (100, 600), "health": (100, 600)}
        recs, _ = character_recommendation(
            make_char(skills=skills, state_extra={"island": "Home"}))
        self.assertIn("Sail to Away", recs)
        # Islands between the skill's and the combat level's are left alone.
        recs, _ = character_recommendation(
            make_char(skills=skills, state_extra={"island": "Kyo"}))
        self.assertNotIn("Sail to", recs)

    def test_recommendation_when_fully_equipped_is_empty(self):
        char = make_char(
            skills={"defense": (100, 10), "attack": (100, 10)},
            state_extra={"task": "None", "island": "Home"},
            items=[
                make_item("Steel 2H Sword", equipped=True),
                make_item("Steel Helmet", equipped=True),
                make_item("Steel Chest", equipped=True),
                make_item("Steel Gloves", equipped=True),
                make_item("Steel Leggings", equipped=True),
                make_item("Steel Boots", equipped=True),
            ],
        )
        recs, has_armor = character_recommendation(char)
        self.assertEqual(recs, "")
        self.assertFalse(has_armor)


# ---------------------------------------------------------------------------
# ?character


class CharacterTest(CommandHarness):
    async def test_single_character_shows_training_and_rest(self):
        char = make_char(
            name="Main",
            state_extra={"restedTime": "3600", "isCaptain": True, "expPerHour": 5000},
            effects=[status_effect()],
        )
        self.single_user(char)
        replies, send = await self.call("character")

        self.assertTrue(replies)
        out = " ".join(replies)
        self.assertIn("Main (1, Lv26) is", out)
        self.assertIn("training strength", out)
        self.assertIn("at Ironhill", out)
        self.assertIn("5,000 exp/hr", out)
        self.assertIn("of rest time", out)
        self.assertIn("as the ship captain", out)
        self.assertIn("Str +50.0%", out)
        self.assertIn("Training time is estimated", out)
        send.assert_awaited()

    async def test_several_characters_are_summarised(self):
        first = make_char(name="Main", index=0)
        second = make_char(name="Alt", index=1)
        self.build(
            {("10", "1"): first, ("10", "2"): second},
            [SimpleNamespace(id="10", login="someone")],
        )
        replies, _ = await self.call("character")
        out = " ".join(replies)
        self.assertIn("Main", out)
        self.assertIn("Alt", out)

    async def test_offline_character_is_flagged(self):
        # A level-up estimate far in the past makes the server time lag behind
        # the exp rate, so the character is reported as offline.
        char = make_char(state_extra={"estimatedTimeForLevelUp": "1970-01-01T00:00:00.000Z"})
        self.single_user(char)
        replies, _ = await self.call("character")
        self.assertIn("OFFLINE,", " ".join(replies))

    async def test_resting_character_is_resting_not_training(self):
        char = make_char(state_extra={"inOnsen": True, "task": "None"})
        self.single_user(char)
        replies, _ = await self.call("character")
        self.assertIn("resting", " ".join(replies))

    async def test_unknown_user_is_treated_as_a_character_name(self):
        # `?character` reads a leading word that isn't a known user as one of
        # the author's character names, as the helper did.
        self.single_user(make_char(name="Main"))
        replies, _ = await self.call("character", "ghost")
        self.assertEqual(
            replies, ["uuh You don't have a character named 'ghost'. You have Main."]
        )

    async def test_no_characters_is_refused(self):
        self.build({}, [SimpleNamespace(id="10", login="someone")])
        replies, _ = await self.call("character")
        self.assertEqual(replies, ["uuh You have no characters."])


# ---------------------------------------------------------------------------
# ?recommend


class RecommendTest(CommandHarness):
    async def test_it_recommends_an_island_and_armor(self):
        char = make_char()
        self.single_user(char)
        replies, _ = await self.call("recommend")
        out = " ".join(replies)
        self.assertIn("Recommendations for", out)
        self.assertIn("[Strength]", out)
        self.assertIn("Sail to", out)
        self.assertIn("set", out)
        self.assertIn("recsymbols", out)

    async def test_fully_equipped_character_needs_nothing(self):
        # Gear at the recommended material is not flagged, and nothing else is
        # pending, so the "all good" message is used. A 2H weapon means no
        # shield is recommended, as in the helper.
        weapon = make_item("Steel 2H Sword", equipped=True)
        char = make_char(
            skills={"defense": (100, 10), "attack": (100, 10)},
            state_extra={"task": "None", "island": "Home"},
            items=[
                weapon,
                make_item("Steel Helmet", equipped=True),
                make_item("Steel Chest", equipped=True),
                make_item("Steel Gloves", equipped=True),
                make_item("Steel Leggings", equipped=True),
                make_item("Steel Boots", equipped=True),
            ],
        )
        self.single_user(char)
        replies, _ = await self.call("recommend")
        self.assertIn("You're all good", " ".join(replies))

    async def test_a_shield_is_recommended_with_a_one_handed_weapon(self):
        char = make_char(items=[make_item("Steel Sword", equipped=True)])
        self.single_user(char)
        replies, _ = await self.call("recommend")
        self.assertIn("set", " ".join(replies))

    async def test_unknown_user_is_refused(self):
        self.build({}, [])
        replies, _ = await self.call("recommend", "ghost")
        self.assertEqual(replies, ["YEP User 'ghost' not found."])


# ---------------------------------------------------------------------------
# ?recsymbols


class RecsymbolsTest(CommandHarness):
    async def test_it_explains_the_letters(self):
        self.build()
        replies, _ = await self.call("recsymbols")
        out = " ".join(replies)
        self.assertIn("H for Helmet", out)
        self.assertIn("asterisk (*)", out)


# ---------------------------------------------------------------------------
# ?inspect


class InspectTest(CommandHarness):
    async def test_it_links_every_character(self):
        first = make_char(name="Main", index=0)
        second = make_char(name="Alt", index=1)
        self.build(
            {("10", "1"): first, ("10", "2"): second},
            [SimpleNamespace(id="10", login="someone")],
        )
        replies, _ = await self.call("inspect")
        out = " ".join(replies)
        self.assertIn("Inspect links for", out)
        self.assertIn("https://www.ravenfall.stream/inspect/char-Main", out)
        self.assertIn("https://www.ravenfall.stream/inspect/char-Alt", out)

    async def test_unknown_user_is_refused(self):
        self.build({}, [])
        replies, _ = await self.call("inspect", "ghost")
        self.assertEqual(replies, ["YEP User 'ghost' not found."])


# ---------------------------------------------------------------------------
# ?resources


class ResourcesTest(CommandHarness):
    async def test_coins_and_inventory_worth(self):
        char = make_char(coins=500, items=[make_item("Bronze Sword", amount=2)])
        self.single_user(char)
        replies, _ = await self.call("resources")
        out = " ".join(replies)
        self.assertIn("has 500 coins", out)
        self.assertIn("Inventory worth:", out)
        self.assertIn("Net worth:", out)

    async def test_no_characters_is_refused(self):
        self.build({}, [SimpleNamespace(id="10", login="someone")])
        replies, _ = await self.call("resources")
        self.assertEqual(replies, ["YEP You have no characters."])


# ---------------------------------------------------------------------------
# ?training


class TrainingTest(CommandHarness):
    async def test_it_lists_the_training_skill(self):
        self.single_user(make_char())
        replies, _ = await self.call("training")
        self.assertIn("is training Strength", " ".join(replies))

    async def test_no_characters_is_refused(self):
        self.build({}, [SimpleNamespace(id="10", login="someone")])
        replies, _ = await self.call("training")
        self.assertEqual(replies, ["YEP You have no characters."])


# ---------------------------------------------------------------------------
# ?where


class WhereTest(CommandHarness):
    async def test_island_location(self):
        self.single_user(make_char())
        replies, _ = await self.call("where")
        out = " ".join(replies)
        self.assertIn("is", out)
        self.assertIn("at Ironhill", out)

    async def test_dungeon_shows_the_dungeon(self):
        self.single_user(make_char(state_extra={"inDungeon": True}))
        replies, _ = await self.call("where")
        self.assertIn("in a dungeon", " ".join(replies))

    # RavenNest stores a player aboard the ferry with no island (it never stores
    # its Ferry island), and the island the ferry takes them to as destination.
    async def test_on_the_ferry_to_an_island(self):
        self.single_user(make_char(state_extra={"island": "None", "destination": "Heim"}))
        replies, _ = await self.call("where")
        self.assertIn("on the ferry to Heim", " ".join(replies))
        self.assertNotIn("sailing the seas", " ".join(replies))

    async def test_on_the_ferry_without_destination(self):
        self.single_user(make_char(state_extra={"island": "None", "destination": "None"}))
        replies, _ = await self.call("where")
        self.assertIn("on the ferry", " ".join(replies))
        self.assertNotIn("on the ferry to", " ".join(replies))

    async def test_null_island_is_the_ferry(self):
        self.single_user(make_char(state_extra={"island": None, "destination": None}))
        replies, _ = await self.call("where")
        self.assertIn("on the ferry", " ".join(replies))

    async def test_own_boat_is_out_at_sea(self):
        self.single_user(make_char(state_extra={"island": "Sea", "destination": "None"}))
        replies, _ = await self.call("where")
        self.assertIn("out at sea", " ".join(replies))
        self.assertNotIn("ferry", " ".join(replies))

    async def test_unknown_user_is_refused(self):
        self.build({}, [])
        replies, _ = await self.call("where", "ghost")
        self.assertEqual(replies, ["YEP User 'ghost' not found."])


# ---------------------------------------------------------------------------
# ?auto


class AutoTest(CommandHarness):
    async def test_infinite_auto_join_and_rest(self):
        char = make_char(state_extra={
            "autoJoinDungeonCounter": 2147483647,
            "autoJoinRaidCounter": 2,
            "isAutoResting": True,
            "autoRestStart": 30,
            "autoRestTarget": 90,
        })
        self.single_user(char)
        replies, _ = await self.call("auto")
        out = " ".join(replies)
        self.assertIn("Auto status for", out)
        # `.capitalize()` lowercases the rest, as the helper did.
        self.assertIn("Dungeons", out)
        self.assertIn("2 raids", out)
        self.assertIn("resting from 30 min to 90 min", out)

    async def test_no_auto_settings(self):
        self.single_user(make_char())
        replies, _ = await self.call("auto")
        self.assertIn("None", " ".join(replies))

    async def test_no_characters_is_refused(self):
        self.build({}, [SimpleNamespace(id="10", login="someone")])
        replies, _ = await self.call("auto")
        self.assertEqual(replies, ["YEP You have no characters."])


# ---------------------------------------------------------------------------
# ?status


class StatusTest(CommandHarness):
    async def test_active_effects(self):
        self.single_user(make_char(effects=[status_effect()]))
        replies, _ = await self.call("status")
        out = " ".join(replies)
        self.assertIn("Active status effects for", out)
        self.assertIn("Strength", out)

    async def test_no_active_effects(self):
        self.single_user(make_char())
        replies, _ = await self.call("status")
        self.assertIn("No active effects", " ".join(replies))

    async def test_no_characters_is_refused(self):
        self.build({}, [SimpleNamespace(id="10", login="someone")])
        replies, _ = await self.call("status")
        self.assertEqual(replies, ["YEP You have no characters."])


# ---------------------------------------------------------------------------
# ?rested


class RestedTest(CommandHarness):
    async def test_not_rested(self):
        self.single_user(make_char())
        replies, _ = await self.call("rested")
        self.assertIn("Not rested", " ".join(replies))

    async def test_rested_with_time(self):
        self.single_user(make_char(state_extra={"restedTime": "7200"}))
        replies, _ = await self.call("rested")
        self.assertIn("Rested with", " ".join(replies))

    async def test_resting_in_the_onsen_says_leaving(self):
        self.single_user(make_char(state_extra={
            "inOnsen": True, "restedTime": "600", "autoRestStart": 0, "autoRestTarget": 120,
        }))
        replies, _ = await self.call("rested")
        out = " ".join(replies)
        self.assertIn("Currently resting", out)
        self.assertIn("Leaving in", out)

    async def test_no_characters_is_refused(self):
        self.build({}, [SimpleNamespace(id="10", login="someone")])
        replies, _ = await self.call("rested")
        self.assertEqual(replies, ["YEP You have no characters."])


# ---------------------------------------------------------------------------
# ?desync


class DesyncTest(CommandHarness):
    async def test_it_reports_the_last_update_time(self):
        char = make_char(state_extra={"estimatedTimeForLevelUp": future_iso()})
        self.single_user(char)
        replies, _ = await self.call("desync")
        out = " ".join(replies)
        self.assertIn("Last update times for", out)
        # A future level-up estimate with a positive exp rate gives a time.
        self.assertNotIn("Unknown", out)

    async def test_no_exp_rate_is_unknown(self):
        char = make_char(state_extra={"expPerHour": 0, "task": "None"})
        self.single_user(char)
        replies, _ = await self.call("desync")
        out = " ".join(replies)
        self.assertIn("Unknown", out)
        self.assertIn("(not training)", out)

    async def test_resting_is_noted(self):
        char = make_char(state_extra={"expPerHour": 0, "inOnsen": True, "task": "None"})
        self.single_user(char)
        replies, _ = await self.call("desync")
        self.assertIn("(resting)", " ".join(replies))

    async def test_sailing_is_noted(self):
        char = make_char(state_extra={
            "expPerHour": 0, "task": "None", "island": "None", "destination": "Ferry",
        })
        self.single_user(char)
        replies, _ = await self.call("desync")
        self.assertIn("(sailing)", " ".join(replies))

    async def test_no_characters_is_refused(self):
        self.build({}, [SimpleNamespace(id="10", login="someone")])
        replies, _ = await self.call("desync")
        self.assertEqual(replies, ["YEP You have no characters."])


# ---------------------------------------------------------------------------
# ?stats


class StatsTest(CommandHarness):
    async def test_a_single_character_lists_every_skill(self):
        self.single_user(make_char())
        replies, _ = await self.call("stats")
        out = " ".join(replies)
        self.assertIn("Stats for", out)
        self.assertIn("Combat level:", out)
        self.assertIn("Total:", out)
        # Seven or more skills are listed with their contractions.
        self.assertIn("Atk", out)

    async def test_a_specific_skill(self):
        self.single_user(make_char(), login="someone")
        replies, _ = await self.call("stats", "attack")
        out = " ".join(replies)
        self.assertIn("Attack", out)
        self.assertNotIn("Total:", out)

    async def test_several_characters_need_a_character_or_skill(self):
        first = make_char(name="Main", index=0)
        second = make_char(name="Alt", index=1)
        self.build(
            {("10", "1"): first, ("10", "2"): second},
            [SimpleNamespace(id="10", login="someone")],
        )
        replies, _ = await self.call("stats")
        out = " ".join(replies)
        self.assertIn("Please specify a character name, index or skill", out)
        self.assertIn("Main and Alt", out)

    async def test_selected_character(self):
        first = make_char(name="Main", index=0)
        second = make_char(name="Alt", index=1)
        self.build(
            {("10", "1"): first, ("10", "2"): second},
            [SimpleNamespace(id="10", login="someone")],
        )
        replies, _ = await self.call("stats", "2", "attack")
        out = " ".join(replies)
        self.assertIn("Alt", out)
        self.assertIn("Attack", out)

    async def test_level_keyword_adds_combat_level(self):
        self.single_user(make_char())
        replies, _ = await self.call("stats", "level")
        self.assertIn("Combat level:", " ".join(replies))

    async def test_resource_and_combat_groups(self):
        self.single_user(make_char())
        replies, _ = await self.call("stats", "resource")
        out = " ".join(replies)
        # Five skills, so full names.
        self.assertIn("Woodcutting", out)
        self.assertNotIn("Attack", out)

        replies, _ = await self.call("stats", "combat")
        out = " ".join(replies)
        # Seven skills (incl. Slayer), so contractions.
        self.assertIn("Atk", out)
        self.assertIn("Magic", out)

    async def test_every_keyword_lists_all_skills(self):
        self.single_user(make_char())
        replies, _ = await self.call("stats", "every")
        out = " ".join(replies)
        self.assertIn("Atk", out)
        self.assertIn("Wood", out)

    async def test_unknown_user_is_treated_as_a_character_name(self):
        # `?stats ghost axe` reads `ghost` as a character name when the Twitch
        # lookup finds no such user, with the author's characters as fallback.
        self.single_user(make_char(name="Main"))
        replies, _ = await self.call("stats", "ghost", "axe")
        self.assertIn("Stats for", " ".join(replies))


# ---------------------------------------------------------------------------
# ?items


class ItemsTest(CommandHarness):
    async def test_it_counts_an_item_across_characters(self):
        char = make_char(items=[make_item("Bronze Sword", amount=3), make_item("Iron Axe", amount=1)])
        self.single_user(char)
        replies, _ = await self.call("items", "bronze sword")
        out = " ".join(replies)
        self.assertIn("Items for", out)
        self.assertIn("Bronze Sword: ×3", out)

    async def test_a_name_that_is_not_held_is_zero(self):
        self.single_user(make_char())
        replies, _ = await self.call("items", "rune sword")
        self.assertIn("×0", " ".join(replies))

    async def test_item_fuzzy_match(self):
        self.single_user(make_char(items=[make_item("Iron Axe", amount=1)]))
        replies, _ = await self.call("items", "iron ax")
        self.assertIn("Iron Axe: ×1", " ".join(replies))

    async def test_no_item_names(self):
        self.build()
        replies, _ = await self.call("items")
        self.assertEqual(replies, ["uuh Please provide one or more item names"])

    async def test_no_valid_item_names_suggests_alternatives(self):
        self.build()
        replies, _ = await self.call("items", "zzzzzzzz")
        out = " ".join(replies)
        self.assertIn("uuh No valid item names were provided.", out)

    async def test_explicit_user(self):
        other = make_char(
            name="Other", user="other", user_id="77", index=0,
            items=[make_item("Iron Axe", amount=2)],
        )
        self.build(
            {("77", "1"): other},
            [SimpleNamespace(id="77", login="other")],
        )
        replies, _ = await self.call("items", "@other", "iron axe")
        out = " ".join(replies)
        self.assertIn("Items for", out)
        self.assertIn("Iron Axe: ×2", out)

    async def test_unknown_named_user_is_refused(self):
        # An explicit `@name` makes the lookup a user lookup, so an unknown
        # name is refused rather than silently counting the author's items.
        self.single_user(make_char())
        replies, _ = await self.call("items", "@ghost", "iron axe")
        self.assertEqual(replies, ["YEP User 'ghost' not found."])


if __name__ == "__main__":
    unittest.main()
