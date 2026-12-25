"""Kick players in the towns: what is recorded of them, what the game is sent, and what they earn."""

import asyncio
import json
import unittest
from collections import deque
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import select

from bot import autojoinrefund, chatplayer, identity, lootlog, ravenfallchannel
from bot.ai_help import data_agent
from bot.ai_help.data_agent import DataAgent
from bot.ai_help.user_prefs import UserPreferenceStore
from bot.cogs import exchange, redeem_rf
from bot.cogs.ai_help import AiHelpCog
from bot.cogs.helper.reminders import Reminder as LiveReminder, ReminderCog
from bot.cogs.redeem_rf import RedeemRFCog
from bot.commands.bans import CommandBans
from bot.commands.enums import UserRole
from bot.commands.global_context import GlobalContext
from bot.config import KICK, TWITCH
from bot.creditlocks import credit_locks
from bot.identity import KickId, chat_platform
from bot.message_builders import SenderBuilder
from bot.models import QueuedScroll, ScrollType
from bot.townlink import NO_ID, TownLink
from database import utils as db_utils
from database.models import (
    Character, LootRecord, PendingExchangeDelivery, SenderData, User, UserCreditIdleEarn, UserCredits,
)
from ravenpy.ravenpy import Character as NestCharacter
from tests.async_case import AsyncTestCase
from tests.test_channel_bugfixes import make_town, set_env
from tests.test_identity import (
    CHAR, KICK_USER, TWITCH_ID, DBCase, player,
)
from tests.test_town_link import KICK_LINK, KICK_SENDER, command, game_message, kick_town, patch_middleman


def sender(platform_id, platform=TWITCH, username="alice"):
    return SenderBuilder(username=username, platform=platform, platform_id=platform_id).build()


def sent(link, platform_id, platform=TWITCH):
    return json.loads(link.for_game(json.dumps(command(sender=sender(platform_id, platform)))))["Sender"]


class ToTheGameTests(AsyncTestCase):
    def test_a_negative_id_never_reaches_a_game(self):
        for ident in ("-77", -77):
            got = sent(KICK_LINK, ident)
            self.assertEqual((got["Platform"], got["PlatformId"]), ("kick", "77"))
            for link in (TownLink("t"), TownLink("t", "hosted")):
                got = sent(link, ident)
                self.assertEqual((got["Platform"], got["PlatformId"], got["Id"]), (None, None, NO_ID))
        both = sent(TownLink("t", "local", ("twitch", "kick")), "-77")
        self.assertEqual((both["Platform"], both["PlatformId"]), ("kick", "77"))

    def test_other_senders_are_as_before(self):
        text = '{"Identifier": "x",  "Sender": {"Platform": "twitch", "PlatformId": "5"}, "Content": "-5"}'
        self.assertIs(TownLink("t").for_game(text), text)
        self.assertEqual(sent(KICK_LINK, "77", "kick")["PlatformId"], "77")
        self.assertIsNone(sent(KICK_LINK, "77", "twitch")["PlatformId"])

    async def test_a_join_with_a_negative_id_is_refused(self):
        calls = patch_middleman(self)
        with self.assertRaises(ValueError):
            await KICK_LINK.send_join(json.dumps(command(sender=sender("-77"))))
        calls.send_to_client.assert_not_awaited()

    async def test_the_streamer_of_a_kick_town(self):
        town = kick_town()
        town.platform_senders[town.channel_name.lower()] = dict(KICK_SENDER)  # a stranger with the town's name
        got = await town.streamer_sender()
        self.assertEqual((got["Platform"], got["PlatformId"], got["IsBroadcaster"]), (None, None, True))
        town.kick_user_id = "900"
        got = await town.streamer_sender()
        self.assertEqual((got["Platform"], got["PlatformId"], got["IsBroadcaster"]), ("kick", "900", True))

    def test_only_the_bots_own_accounts_may_stop_a_rush(self):
        set_env(self, BOT_USER_ID="99", KICK_BOT_USER_ID="98")
        town = make_town()

        def kept_back(platform, platform_id):
            return town.tower_vote_command(command(
                "tower_command", {"Platform": platform, "PlatformId": platform_id}, content=json.dumps("rush stop")))

        self.assertFalse(kept_back("twitch", "99") or kept_back(None, "99") or kept_back("kick", "98"))
        self.assertTrue(kept_back("kick", "99") and kept_back("twitch", "98") and kept_back("twitch", None))


class TownCase(DBCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.town = kick_town()
        self.town.manager.identities = self.identities
        for module in (ravenfallchannel, redeem_rf, exchange, lootlog, data_agent, autojoinrefund, chatplayer):
            patcher = mock.patch.object(module, "get_async_session", self.session)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def settle(self):
        """Wait for the tasks a message started."""
        for _ in range(3):
            await asyncio.gather(*(t for t in asyncio.all_tasks() if t is not asyncio.current_task()))


class RecordingTests(TownCase):
    async def test_a_kick_command_makes_a_kick_user_not_a_twitch_one(self):
        await self.town.process_ravenbot_message(command("task", dict(KICK_SENDER)), None)
        await self.settle()
        self.assertEqual([u.twitch_id for u in await self.rows(User)], [-77])
        self.assertEqual(self.identities.known(KickId(77)).display_name, "Alice")
        row, = await self.rows(SenderData)
        self.assertEqual((row.channel_platform, row.platform_id, row.username), ("kick", "77", "alice"))
        self.town.record_user.assert_not_awaited()

    async def test_the_sender_data_is_there_after_a_restart(self):
        await self.town.process_ravenbot_message(command("task", {**KICK_SENDER, "IsModerator": True}), None)
        await self.settle()
        self.town.platform_senders.clear()
        got = await self.town.get_sender_data("Alice")
        self.assertEqual((got["Platform"], got["PlatformId"], got["IsModerator"]), ("kick", "77", False))

    async def test_a_kick_town_does_not_use_its_old_twitch_senders(self):
        async with self.session() as session:
            await db_utils.record_sender_data(session, "twitch", self.town.channel_id, sender("5"))
        self.assertIsNone((await self.town.get_sender_data("alice"))["PlatformId"])
        twitch = make_town()
        twitch.channel_id = self.town.channel_id
        self.assertEqual((await twitch.get_sender_data("alice"))["PlatformId"], "5")

    async def test_a_twitch_town_does_not_use_kick_senders(self):
        async with self.session() as session:
            await db_utils.record_kick_sender_data(session, self.town.channel_id, dict(KICK_SENDER))
        twitch = make_town()
        twitch.channel_id = self.town.channel_id
        self.assertIsNone((await twitch.get_sender_data("alice"))["PlatformId"])
        async with self.session() as session:
            self.assertEqual(await db_utils.get_channel_sender_map(session, self.town.channel_id), {})

    async def test_a_name_two_kick_users_go_by_is_nobodys_id(self):
        for platform_id in ("77", "78", "77"):
            await self.town.process_ravenbot_message(command("task", {**KICK_SENDER, "PlatformId": platform_id}), None)
        await self.settle()
        self.assertIsNone((await self.town.get_sender_data("alice"))["PlatformId"])
        async with self.session() as session:
            await db_utils.record_kick_sender_data(session, self.town.channel_id, {**KICK_SENDER, "PlatformId": "78"})
        self.town.platform_senders.clear()
        self.assertIsNone((await self.town.get_sender_data("alice"))["PlatformId"])

    async def test_a_character_goes_to_who_ravennest_says(self):
        """The game puts the id of whoever typed on the player it found by name."""
        self.nest.players = [player(twitch=TWITCH_ID)]
        await self.identities.start()
        message = game_message("Hi")
        message["Recipent"]["CharacterId"] = CHAR
        await self.town.process_ravenfall_message(message, None)
        for _ in range(100):
            if rows := await self.rows(Character):
                break
            await asyncio.sleep(0.02)
        self.assertEqual([(c.id, c.twitch_id) for c in rows], [(CHAR, TWITCH_ID)])

    async def test_speaking_for_a_character(self):
        await self.see()
        await self.link()
        await self.add(User(twitch_id=-66, name="other"), Character(id="kickonly", twitch_id=-66),
                       User(twitch_id=8, name="tw"), Character(id="twitchonly", twitch_id=8))

        async def ids(town, char):
            got = await town.build_sender_from_character_id(char, default_username="x")
            got = sent(town.link, got["PlatformId"], got["Platform"])
            return got["Platform"], got["PlatformId"]

        self.assertEqual(await ids(self.town, CHAR), ("kick", "55"))
        self.assertEqual(await ids(self.town, "kickonly"), ("kick", "66"))
        self.assertEqual(await ids(self.town, "twitchonly"), (None, None))
        twitch = make_town()
        twitch.manager.identities = self.identities
        self.assertEqual(await ids(twitch, CHAR), ("twitch", "777"))
        self.assertEqual(await ids(twitch, "kickonly"), ("twitch", ""))

    async def test_loot_in_a_kick_town_is_not_a_twitch_users_of_that_name(self):
        await self.add(User(twitch_id=5, name="alice"), User(twitch_id=-77, name="bob"))
        for by_name in (True, False):
            recorder = lootlog.LootRecorder("1", by_name=by_name)
            await lootlog.record_many("1", "raid", [lootlog.Loot("alice", "I"), lootlog.Loot("bob", "I")],
                                      by_name=recorder.by_name)
        self.assertEqual([r.user_id for r in await self.rows(LootRecord)], ["5", None, None, None])


class EarningTests(TownCase):
    async def idle(self, times=3):
        channel = SimpleNamespace(
            channel_id="1", channel_name="town", on_kick=True,
            get_players=mock.AsyncMock(return_value=[{"id": CHAR, "name": "alice"}]),
        )
        cog = RedeemRFCog.__new__(RedeemRFCog)
        cog.global_context = SimpleNamespace(
            ravenfall_manager=SimpleNamespace(channels=[channel], identities=self.identities))
        for _ in range(times):
            await RedeemRFCog.idle_points._coro(cog)
            async with self.session() as session:
                record = (await session.execute(select(UserCreditIdleEarn))).scalar_one_or_none()
                if record is not None:
                    record.last_seen_timestamp -= timedelta(seconds=30)
            await asyncio.sleep(0.05)
        self.assertEqual(channel.get_players.await_args.kwargs, {"max_age": 12.0}, "the same query as before")

    async def test_a_kick_player_earns_idle_credits(self):
        await self.add(User(twitch_id=55, name="stranger"))
        self.nest.players = [player(kick=55)]
        await self.identities.start()
        with mock.patch.object(identity, "LOOKUP_GAP", 0):
            await self.idle(2)
            async with self.session() as session:
                interval = (await db_utils.get_channel(session, id="1", name="town")).idle_earn_interval
                (await session.execute(select(UserCreditIdleEarn))).scalar_one().total_time = interval - 1
            await self.idle(2)
        self.assertEqual(await self.credits(55), 0)
        earned = await self.credits(-55)
        self.assertGreater(earned, 0)
        await self.link()
        self.assertEqual(await self.credits(TWITCH_ID), earned)
        self.assertEqual(len(await self.rows(UserCreditIdleEarn)), 1)

    async def test_queued_scrolls_are_refunded_to_who_they_are_now(self):
        await self.see()
        town = make_town()
        town.scroll_queue = deque([
            QueuedScroll(ScrollType.RAID, None, None, "-55", 25),
            QueuedScroll(ScrollType.RAID, None, None, "55", 25),
        ])
        town.scroll_in_use, town.save_scroll_queue = None, mock.AsyncMock()
        await self.link()
        removed = await town.refund_user_scrolls(str(TWITCH_ID))
        self.assertEqual((len(removed), await self.credits(TWITCH_ID), await self.credits(55)), (1, 25, 0))


class ExchangeTests(TownCase):
    async def test_owed_items_go_to_their_owner_not_to_the_name(self):
        rows = [PendingExchangeDelivery(twitch_user_id=who, user_login="alice") for who in ("5", "-77")]
        players = [{"id": CHAR, "name": "Alice"}]
        self.assertEqual(await exchange.owed_here(self.town, players, rows), [])
        await self.add(Character(id=CHAR, twitch_id=-77))
        owed, = await exchange.owed_here(self.town, players, rows)
        self.assertEqual((owed.user_id, owed.name, owed.rows), ("-77", "Alice", rows[1:]))
        self.assertEqual((owed.sender["CharacterId"], owed.sender["PlatformId"]), (CHAR, "77"))
        two = players + [{"id": "other", "name": "alice"}]
        self.assertEqual(await exchange.owed_here(self.town, two, rows), [], "the game could give them to either")

    async def test_a_kick_name_does_not_pass_for_a_stock_account(self):
        await self.add(
            SenderData(channel_platform="kick", channel_platform_id="1", username="stock", display_name="victim"),
            SenderData(channel_platform="twitch", channel_platform_id="1", username="stock", display_name="StockBot"),
        )
        here = SimpleNamespace(characters=[SimpleNamespace(login="stock")])
        with mock.patch.object(exchange, "get_town_helpers", mock.AsyncMock(return_value=here)):
            names = await exchange.get_stock_account_names(SimpleNamespace(channel_id="1"))
        self.assertEqual(names, {"stock": {"stock", "stockbot"}})

    async def test_an_exchange_keeps_its_id_until_it_ends(self):
        await self.see()
        await self.give(-55, 10)
        cog = SimpleNamespace(active={}, _start=mock.Mock())
        item = mock.MagicMock(craft_ingredients=[], craft_amount=1)
        ctx = SimpleNamespace(
            message=SimpleNamespace(author_id="-55", author_login="a", author_name="A", id="m", reply=mock.AsyncMock()),
            prefix="!", invoked_with="x", parameters_text="")
        with (mock.patch.object(exchange, "exchange_problem", return_value=None),
              mock.patch.object(exchange, "count_problem", return_value=None)):
            await exchange.ExchangeCog._begin(cog, ctx, item, 1, SimpleNamespace(channel_name="t", channel_id="1"), "craft")
        run = cog.active["-55"]
        await self.link()
        self.assertEqual(self.identities.known(KICK_USER).user_id, -55)
        credit_locks.unpin(run.user_id)
        await self.link()
        self.assertEqual(await self.credits(TWITCH_ID), 10)


class ElsewhereTests(TownCase):
    def test_ravennests_characters_without_a_twitch_login(self):
        class Data(dict):
            def __missing__(self, key):
                return None

        data = Data(id="c", userId="u", userName="n", identifier="1", characterIndex=0, twitch=None)
        data["resources"] = {"coins": 1}
        character = NestCharacter.__new__(NestCharacter)
        try:
            character.__init__(data)
        except (TypeError, KeyError, AttributeError):
            pass  # the rest of a character isn't what this is about
        self.assertIsNone(character.twitch_id)
        self.assertEqual(character.coins, 1)

    def test_the_platform_of_a_chat_event(self):
        for name, expected in (("Kick", KICK), ("Twitch", TWITCH), ("Unknown", TWITCH)):
            self.assertEqual(chat_platform(SimpleNamespace(platform=SimpleNamespace(name=name))), expected)
        self.assertEqual(chat_platform(SimpleNamespace()), TWITCH)

    async def test_reminders_in_memory(self):
        cog = ReminderCog(SimpleNamespace(global_context=GlobalContext(), dispatchers={}))
        now = datetime.now()
        cog._add_active(LiveReminder(
            user_name="a", user_id="-55", channel_name="t", channel_id="1", description="d", start_time=now, end_time=now))
        await self.see()
        await self.link()
        self.assertEqual(list(cog.active_reminders_user), ["t_777"])
        cog._remove_active_user(cog.active_reminders[0])
        self.assertEqual(cog.active_reminders_user, {})

    async def test_who_may_edit_memories(self):
        cog = AiHelpCog.__new__(AiHelpCog)
        cog._trusted = {"alice": "5", "kick:bob": "-55"}
        identity.subscribe(cog._user_changed)
        user = {UserRole.USER}
        self.assertTrue(cog.is_trusted("alice", "6", user) and cog.is_trusted("renamed", "-55", user))
        self.assertFalse(cog.is_trusted("alice", "-6", user) or cog.is_trusted("alice", "6", user, KICK))
        await self.see()
        await self.link()
        self.assertTrue(cog.is_trusted("x", str(TWITCH_ID), user))

    async def test_preferences_by_name_are_never_a_kick_users(self):
        store = UserPreferenceStore(session_factory=self.session)
        await store.set("-55", "pronouns", "they/them", user_login="alice")
        self.assertEqual(await store.resolve_user_id("5", "alice"), "5")
        await store.set("6", "pronouns", "they/them", user_login="alice")
        self.assertEqual(await store.resolve_user_id("5", "alice"), "6")

    async def test_the_data_agent_does_not_take_a_kick_caller_for_a_twitch_user(self):
        await self.add(User(twitch_id=5, name="alice"), User(twitch_id=-55, name="bob"))
        agent = DataAgent.__new__(DataAgent)
        agent.global_context = GlobalContext()

        async def twitch_id(login, caller_id):
            return await agent._twitch_id_for(login, caller_username="alice", caller_user_id=caller_id)

        self.assertIsNone(await twitch_id("alice", "-77"))
        self.assertEqual(await twitch_id("alice", "6"), "6")
        self.assertIsNone(await twitch_id("bob", "6"))


if __name__ == "__main__":
    unittest.main()
