"""Commands from Kick chat: who the chatter is in the game, and what is sent, paid and said for them."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bot import exchange_log
from bot.ai_help import chatlog as ai_chatlog, memory as ai_memory, user_prefs as ai_user_prefs
from bot.ai_help.client import ToolError
from bot.ai_help.data_agent import DataAgent
from bot.ai_help.service import AiHelpService
from bot.ai_help.sync import SourceSyncer
from bot.ai_help.types import AskContext
from bot.cogs import ai_help as ai_help_cog, autojoin_refund, control, exchange, redeem_rf, tower_vote
from bot.cogs.ai_help import AiHelpCog
from bot.cogs.autojoin_refund import AutoJoinRefundCog
from bot.cogs.command_bans import CommandBansCog
from bot.cogs.control import ControlCog
from bot.cogs.exchange import ExchangeCog
from bot.cogs.helper import reminders
from bot.cogs.helper.characters import HelperCharactersCog
from bot.cogs.helper.reminders import Reminder as LiveReminder, ReminderCog
from bot.cogs.loot import LootCog
from bot.cogs.redeem_rf import RedeemRFCog
from bot.cogs.tower_vote import TowerVoteCog
from bot.commands.bans import CommandBans
from bot.commands.dispatchers import CommandDispatcher, TwitchRedeemDispatcher
from bot.commands.enums import Dispatcher, EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.event_sources import KickEventSource
from bot.commands.events import TwitchMessageEvent
from bot.commands.global_context import GlobalContext
from bot.config import KICK
from bot.identity import KickId
from bot.kick.messages import PlatformId, RepliedTo
from bot.kick.sending import SendResult, SendStatus
from database.models import AutoJoinRefund, Character, ChatMessage, LootRecord, Reminder, User
from utils import charutils
from tests.ai_help_fakes import ScriptedClient, seed_kb, text
from tests.test_ai_help_agents import make_settings
from tests.test_channel_bugfixes import make_town, set_env
from tests.test_identity import CHAR, OTHER_CHAR, TWITCH_ID
from tests.test_identity_towns import TownCase
from tests.test_kick_events import incoming

STRANGER = {"id": OTHER_CHAR, "name": "alice", "coins": 0}  # a Twitch player with the chatter's Kick name
MINE = {"id": CHAR, "name": "Person", "coins": 0}  # the chatter's player, under the name the game has
OWNER_KICK, BOT_KICK = "2", "4"


class FakeKick:
    """The part of `KickConnection` that commands use."""

    bot_kick_id = BOT_KICK
    bot_name = "TheBot"

    def __init__(self):
        self.said: list[tuple[str, str, str | None]] = []
        self.result: SendResult | None = None
        self.up = True

    def can_chat(self, channel_id):
        return self.up

    async def send(self, channel_id, message, *, reply_to=None):
        self.said.append((channel_id, message, reply_to))
        return self.result or SendResult(SendStatus.SENT, (f"bot-{len(self.said)}",))


class KickChatCase(TownCase):
    """A Kick town whose chat goes through the real event source, dispatcher and cogs."""

    cogs: tuple = ()

    async def asyncSetUp(self):
        await super().asyncSetUp()
        set_env(self, OWNER_TWITCH_ID="1", OWNER_KICK_ID=OWNER_KICK, BOT_USER_ID="3", KICK_BOT_USER_ID=BOT_KICK,
                OWNER_TWITCH_USERNAME="owner")
        for module in (control, reminders, ai_help_cog, ai_chatlog, ai_memory, ai_user_prefs, charutils, exchange_log):
            patcher = mock.patch.object(module, "get_async_session", self.session)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.players = [dict(STRANGER), dict(MINE)]
        self.town.get_players = mock.AsyncMock(side_effect=lambda **_: self.players)
        self.town.is_restarting = lambda: False
        self.town.ravenfall_message_listeners = []
        self.kick = FakeKick()
        self.bans = CommandBans(self.session)
        self.gctx = GlobalContext(kick=self.kick, command_bans=self.bans)
        self.gctx.ravenfall_manager = self.town.manager
        self.town.manager.channels = [self.town]
        self.town.manager.get_channel = self._get_channel
        self.events = EventManager(self.gctx)
        self.events.add_dispatcher(CommandDispatcher())
        self.events.add_dispatcher(CommandDispatcher(prefix="?", dispatcher_id=Dispatcher.HelperCommand))
        self.events.add_dispatcher(TwitchRedeemDispatcher())
        for cog in self.cogs:
            await self.events.add_cog(cog)
            self.addAsyncCleanup(self.events.cogs[cog.__name__].stop)
        self.source = KickEventSource(self.kick, self.identities, self.events.command_prefixes)
        self.events.add_event_source(self.source)
        # The stranger is a Twitch user, and known as the owner of that character
        await self.add(User(twitch_id=5, name="alice"), Character(id=OTHER_CHAR, twitch_id=5))

    def _get_channel(self, *, channel_id=None, channel_name=None):
        ours = str(channel_id) == self.town.channel_id or channel_name == self.town.channel_name
        return self.town if ours else None

    async def link_them(self):
        """RavenNest says the chatter is TWITCH_ID, and MINE is theirs."""
        await self.see(login="alice", display_name="Alice", color="")
        await self.link()

    async def own_character(self):
        """The chatter has no Twitch login, and MINE is theirs."""
        await self.see(login="alice", display_name="Alice", color="")
        await self.add(Character(id=CHAR, twitch_id=-55))

    async def say(self, message, **values) -> list[str]:
        """What the bot says when "Alice" (unless told otherwise) types this in Kick chat."""
        before = len(self.kick.said)
        values = {"sender": "55", "name": "Alice", **values}
        await self.source.on_message(incoming(message, **values))
        return [said for _, said, _ in self.kick.said[before:]]


class ItemsAndCredits(KickChatCase):
    cogs = (RedeemRFCog, AutoJoinRefundCog, LootCog)

    async def asyncSetUp(self):
        # Their routines write to the database at once, and aren't what's tested
        for cog, routine in ((RedeemRFCog, "idle_points"), (AutoJoinRefundCog, "purge"), (LootCog, "purge")):
            patcher = mock.patch.object(cog, routine, SimpleNamespace(start=mock.Mock(), cancel=mock.Mock()))
            patcher.start()
            self.addCleanup(patcher.stop)
        await super().asyncSetUp()
        cog = self.events.cogs["RedeemRFCog"]
        cog.item_price_dict = {"rune sword": 10}
        self.send_items, self.send_coins = mock.AsyncMock(), mock.AsyncMock()
        for module, name, fake in (
            (redeem_rf, "send_items", self.send_items), (redeem_rf, "send_coins", self.send_coins),
            (autojoin_refund, "send_coins", self.send_coins),
        ):
            patcher = mock.patch.object(module, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_buying_goes_to_the_linked_players_character(self):
        await self.link_them()
        await self.give(TWITCH_ID, 100)
        said = await self.say("!credits buy rune sword 2")
        self.assertEqual(self.send_items.await_args.args[0], "Person")
        self.assertEqual(await self.credits(TWITCH_ID), 80)
        self.assertIn("You have been given 2×", said[-1])
        self.assertEqual(self.kick.said[-1][2], "m1", "it replies to the message")

    async def test_buying_without_a_twitch_login(self):
        await self.own_character()
        await self.give(-55, 100)
        await self.say("!credits buy rune sword")
        self.assertEqual(self.send_items.await_args.args[0], "Person")
        self.assertEqual(await self.credits(-55), 90)

    async def test_a_strangers_player_gets_nothing(self):
        """Alice on Kick isn't playing; alice in the game is somebody on Twitch."""
        await self.see()
        await self.give(-55, 100)
        await self.add(Character(id=CHAR, twitch_id=9), AutoJoinRefund(
            twitch_id="5", char_id=OTHER_CHAR, channel_id="1", kind="raid", coins=500, timestamp=datetime(2026, 1, 1)))
        self.town.autojoin_refunds, self.town.autojoin_refund_daily_limit = True, 0
        for command in ("!credits buy rune sword", "!autorefund", "!loot"):
            with self.subTest(command):
                self.assertIn("You are not in the game", (await self.say(command))[-1])
        self.send_items.assert_not_awaited()
        self.send_coins.assert_not_awaited()
        self.assertEqual((await self.credits(-55), await self.credits(5)), (100, 0))

    async def test_a_player_ravennest_was_not_asked_about_yet(self):
        await self.give(-55, 100)
        said = await self.say("!credits buy rune sword")
        self.assertIn("If you just joined, try again in a minute", said[-1])
        self.send_items.assert_not_awaited()

    async def test_two_players_of_one_name(self):
        await self.own_character()
        await self.give(-55, 100)
        self.players = [{**STRANGER, "name": "person"}, dict(MINE)]
        self.assertIn("Two players here are called Person", (await self.say("!credits buy rune sword"))[-1])
        self.send_items.assert_not_awaited()
        self.assertEqual(await self.credits(-55), 100)

    async def test_auto_join_refunds(self):
        await self.link_them()
        self.town.autojoin_refunds, self.town.autojoin_refund_daily_limit = True, 0
        await self.add(AutoJoinRefund(
            twitch_id=str(TWITCH_ID), char_id=CHAR, channel_id="1", kind="raid", coins=500,
            timestamp=datetime.now(timezone.utc).replace(tzinfo=None)))
        await self.say("!autorefund")
        self.assertEqual((self.send_coins.await_args.args[0], self.send_coins.await_args.args[2]), ("Person", 500))

    async def test_gifts_by_the_owner(self):
        await self.link_them()
        owner = {"sender": OWNER_KICK, "name": "Boss"}
        await self.say("!giftto kick:alice coins 5", **owner)
        self.assertEqual(self.send_coins.await_args.args[0], "Person")
        # On Kick a plain name is a Kick name first
        await self.say("!giftto alice coins 5", **owner)
        self.assertEqual(self.send_coins.await_args.args[0], "Person")
        await self.say("!giftto twitch:alice coins 5", **owner)
        self.assertEqual(self.send_coins.await_args.args[0], "alice")
        self.send_coins.reset_mock()
        await self.say("!giftto alice coins 5", sender="66", name="owner")
        self.send_coins.assert_not_awaited()

    async def test_credits_added_to_a_name(self):
        await self.see(login="alice", display_name="Alice", color="")
        await self.say("!addcredits alice 7", sender=OWNER_KICK, name="Boss")
        self.assertEqual((await self.credits(-55), await self.credits(5)), (7, 0))

    async def test_a_banned_chatter(self):
        await self.own_character()
        await self.give(-55, 100)
        await self.bans.ban("kick:alice", "-55", ["credits buy"], added_by="x")
        await self.say("!credits buy rune sword")
        self.send_items.assert_not_awaited()

    async def test_loot_is_the_chatters_own(self):
        await self.link_them()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for item, name, user_id in (
            ("mine sword", "person", str(TWITCH_ID)), ("named sword", "person", None),
            ("theirs sword", "alice", "5"), ("former sword", "person", "8"),
        ):
            await self.add(LootRecord(
                channel_id="1", event_id=item, source="raid", player_name=name, user_id=user_id, item_name=item,
                found_at=now))
        said = " ".join(await self.say("!loot"))
        self.assertIn("mine sword", said)
        self.assertIn("named sword", said)
        self.assertNotIn("theirs sword", said)
        self.assertNotIn("former sword", said)

    async def test_twitch_buys_by_login_without_asking_the_game(self):
        self.town = make_town()
        self.town.manager.channels, self.town.manager.get_channel = [self.town], self._get_channel
        self.town.manager.identities = self.identities
        self.town.get_players = mock.AsyncMock()
        self.gctx.ravenfall_manager = self.town.manager
        await self.give(5, 100)
        await self.events.process_event(twitch_event("!credits buy rune sword"))
        self.assertEqual(self.send_items.await_args.args[0], "alice")
        self.assertEqual(await self.credits(5), 90)
        self.town.get_players.assert_not_awaited()


def twitch_event(message, user="alice", user_id="5", roles=None, chat=None):
    return TwitchMessageEvent(
        platform=EventSource.Twitch, data=mock.Mock(), text=message, id="t1", author_login=user, author_name=user,
        author_id=user_id, author_roles=roles or {UserRole.USER}, room_name="town", room_id="1",
        bot_user_login="bot", bot_user_name="bot", bot_user_id="3", bot_twitch=mock.Mock(), channel_twitch=None,
        twitch_chat=chat or mock.AsyncMock(),
    )


class TowerVotes(KickChatCase):
    cogs = (TowerVoteCog,)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.players = [dict(STRANGER), {**MINE, "intower": True}]
        self.town.tower_rush_running = lambda: True
        self.town.force_tower_command = mock.AsyncMock()
        self.town.send_tower_as = mock.AsyncMock()
        self.cog = self.events.cogs["TowerVoteCog"]
        patcher = mock.patch.object(tower_vote, "REOPEN_DELAY_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_one_person_has_one_vote(self):
        await self.link_them()
        await self.say("!towerrushstop")
        vote = self.cog._votes(self.town).vote
        await self.say("no", sender="66", name="Bob")
        await self.events.process_event(twitch_event("yes", user="person", user_id=str(TWITCH_ID)))
        self.assertEqual(vote.tally(), (1, 1))

    async def test_a_banned_ballot(self):
        await self.see()
        await self.see(KickId(66), login="bob", display_name="Bob", color="")
        await self.bans.ban("kick:bob", "-66", ["towerrushstop"], added_by="x")
        await self.say("!towerrushstop")
        await self.say("no", sender="66", name="Bob")
        self.assertEqual(self.cog._votes(self.town).vote.tally(), (1, 0))

    async def test_a_restart_opens_the_tower_for_the_chatters_own_player(self):
        await self.link_them()
        await self.say("!towerrestart", is_moderator=True)
        self.town.force_tower_command.assert_awaited_once_with("close", correlation_id="m1")
        call = self.town.send_tower_as.await_args
        self.assertEqual((call.args[0], call.kwargs["sender"]["CharacterId"]), ("Person", CHAR))

    async def test_a_restart_by_somebody_who_is_not_playing(self):
        await self.see()
        await self.add(Character(id=CHAR, twitch_id=9))
        await self.say("!towerrestart", is_moderator=True)
        self.town.send_tower_as.assert_not_awaited()
        self.assertIn("opens it again", self.town.send_chat_message.await_args.args[0])

    async def test_nothing_the_bot_or_ravenbot_says_counts(self):
        await self.say("!towerrushstop", sender=BOT_KICK, name="TheBot", is_own=True)
        await self.say("!towerrushstop", sender="99", name="@Ravenfall", is_ravenbot=True)
        self.assertIsNone(self.cog._votes(self.town).vote)


class NamingPeople(KickChatCase):
    cogs = (CommandBansCog, ControlCog, HelperCharactersCog, ExchangeCog)
    OWNER = {"sender": OWNER_KICK, "name": "Boss"}

    async def test_bans_name_kick_users(self):
        await self.see(login="alice", display_name="Alice", color="")
        for command in ("!cmdban kick:alice exchange", "!control ban alice"):
            await self.say(command, **self.OWNER)
        self.assertTrue(self.bans.is_banned("alice", "-55", "exchange", platform=KICK))
        self.assertTrue(self.bans.is_banned("alice", "-55", "control", platform=KICK))
        self.assertFalse(self.bans.is_banned("alice", "5", "exchange"), "the Twitch user of that name")
        await self.say("!cmdunban kick:alice exchange", **self.OWNER)
        self.assertFalse(self.bans.is_banned("alice", "-55", "exchange", platform=KICK))

    async def test_an_answer_is_never_a_command(self):
        """The official RavenBot would run it."""
        await self.see()
        said = await self.say("!control enable", **self.OWNER)
        self.assertTrue(said[0].startswith("· !control is now"), said)

    async def test_whose_characters(self):
        """`?training` and the others: by account, and a stranger's name is never enough."""
        self.gctx.ravennest = SimpleNamespace()
        asked = []

        async def by_account(_rf, account_id):
            asked.append(account_id)
            return []

        async def by_twitch(_twitch, _rf, **who):
            asked.append(who)
            return []

        with (mock.patch.object(charutils, "get_account_characters", by_account),
              mock.patch.object(charutils, "get_characters", by_twitch)):
            self.assertIn("I don't know your Ravenfall account yet", (await self.say("?training"))[-1])
            self.assertEqual(asked, [])
            await self.link_them()
            await self.say("?training", message_id="m2", sender="55")
        self.assertEqual(asked, [{"user_id": str(TWITCH_ID)}])

    async def test_an_exchange_needs_the_chatters_own_player(self):
        await self.see()
        await self.add(Character(id=CHAR, twitch_id=9))
        runs = []  # run here, to its end: until then it holds the chatter's id in place
        with (mock.patch.object(ExchangeCog, "_start", lambda _cog, run: runs.append(run)),
              mock.patch.object(exchange, "get_sendable_stock", mock.AsyncMock()) as stock):
            await self.say("!exchange craft rune sword")
            await runs[0].run()
        said = [c.args[0] for c in self.town.send_chat_message.await_args_list]
        self.assertIn("You are not in the game", " ".join(said))
        stock.assert_not_awaited()


class DataAgentOnKick(KickChatCase):
    async def test_whose_characters(self):
        agent = DataAgent.__new__(DataAgent)
        self.gctx.ravennest = SimpleNamespace(get_character_from_id=mock.AsyncMock(return_value=None))
        agent.global_context = self.gctx
        ctx = AskContext("alice", "-55", "user", "town", "1", True, platform=KICK)
        agent._require_ravennest = lambda: self.gctx.ravennest
        with (mock.patch.object(charutils, "get_characters", mock.AsyncMock(return_value=["theirs"])) as by_id,
              mock.patch.object(charutils, "get_account_characters", mock.AsyncMock(return_value=["mine"]))):
            with self.assertRaises(ToolError):  # not the characters of alice on Twitch
                await agent._characters_on_kick("alice", ctx)
            by_id.assert_not_awaited()
            await self.link_them()
            ctx = replace(ctx, caller_user_id=str(TWITCH_ID), player_name="Person")
            for name in ("alice", "Person"):
                self.assertEqual(await agent._characters_on_kick(name, ctx), ["theirs"])
            self.assertEqual({c.kwargs["user_id"] for c in by_id.await_args_list}, {str(TWITCH_ID)})


class Controllable(KickChatCase):
    async def test_the_streamers_characters_go_by_id(self):
        helper = SimpleNamespace(char_id=CHAR.upper(), login="person")
        players = [dict(MINE), {"id": "x", "name": "helper2"}]
        named = SimpleNamespace(char_id="somewhere-else", login="helper2")
        self.assertEqual(await control.controllable_players(self.town, [helper, named], players), {"person"})
        self.assertEqual(await control.controllable_players(
            self.town, [helper], [*players, {"id": "y", "name": "PERSON"}]), set())


class Reminders(KickChatCase):
    cogs = (ReminderCog,)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cog = self.events.cogs["ReminderCog"]

    async def due(self, cog=None):
        cog = cog or self.cog
        await cog._tick(datetime.now() + timedelta(hours=1))
        for _ in range(200):
            if not any(t.get_coro().__name__ == "_send_reminder" for t in cog._tasks):
                return
            await asyncio.sleep(0.01)

    async def test_it_is_said_on_kick_after_a_restart(self):
        await self.say("!remind 5 water the plants")
        row, = await self.rows(Reminder)
        self.assertEqual((row.platform, row.user_id), (KICK, "-55"))
        again = ReminderCog(self.events)
        await again.load_reminders_from_db()
        await self.due(again)
        self.assertEqual(self.kick.said[-1], ("1", "@alice ⏰ water the plants (5m)", None))
        self.assertEqual(await self.rows(Reminder), [])

    async def test_it_waits_while_kick_is_away(self):
        await self.say("!remind 5 tea")
        self.kick.said.clear()
        self.kick.up = False
        await self.due()
        self.assertEqual((self.kick.said, len(await self.rows(Reminder))), ([], 1))
        self.kick.up = True
        await self.cog._retry_unsent()
        self.assertEqual((len(self.kick.said), await self.rows(Reminder)), (1, []))

    async def test_one_that_was_refused_is_tried_again_and_one_that_may_be_there_is_not(self):
        for status, left in ((SendStatus.FAILED, 1), (SendStatus.UNKNOWN, 0)):
            with self.subTest(status):
                self.kick.result = None
                now = datetime.now()
                reminder = LiveReminder(
                    user_name="alice", user_id="-55", channel_name="town", channel_id="1", description="tea",
                    start_time=now, end_time=now + timedelta(minutes=5), platform=KICK)
                await self.cog.save_reminder_to_db(reminder)
                self.cog._add_active(reminder)
                self.kick.result = SendResult(status)
                await self.due()
                self.assertEqual(len(self.cog.unsent_messages), left)
                self.kick.result = None
                await self.cog._retry_unsent()
                self.assertEqual((self.cog.unsent_messages, await self.rows(Reminder)), ([], []))

    async def test_a_twitch_reminder_never_goes_to_kick(self):
        await self.events.process_event(twitch_event("!remind 5 tea"))
        await self.due()
        self.assertEqual((self.kick.said, len(self.cog.unsent_messages)), ([], 1))


class Ask(KickChatCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        nest = base / "RavenNest"
        nest.mkdir()
        seed_kb(base / "kb")
        self.client = ScriptedClient({"small": [], "data": [], "router": [], "big": []})
        settings = make_settings(
            base, ai_help_ravennest_dir=str(nest), ai_help_followup_window_seconds=0, ai_help_user_rate_limit=20,
            ai_help_channel_rate_limit=20, ai_help_chat_log_enabled=True,
        )
        self.service = AiHelpService(
            settings, self.gctx, channelbot_root=base, client=self.client, syncer=SourceSyncer([]))
        await self.events.add_cog(AiHelpCog, service=self.service)
        self.cog = self.events.cogs["AiHelpCog"]
        self.cog._lookup_twitch_id = mock.AsyncMock(side_effect=AssertionError("asked Twitch about a Kick user"))
        self.addAsyncCleanup(self.cog.stop)

    async def ask(self, message, answer, **values):
        self.client.script["small"].append(text(answer))
        said = await self.say(message, **values)
        before = len(self.kick.said) - len(said)
        await self.cog.wait_idle()
        return [s for _, s, _ in self.kick.said[before:] if s != "Thinking..."]

    def question(self):
        return self.client.requests[-1]["messages"][-1]["content"]

    async def test_a_question_and_a_reply_to_the_answer(self):
        await self.link_them()
        said = await self.ask("!ask what is a duskbrand?", "It is a sword.")
        self.assertEqual(said, ["[AI] It is a sword."])
        self.assertEqual(self.kick.said[-1], ("1", said[0], "m1"))
        facts = json.dumps(self.client.requests[-1]["messages"][1:])
        self.assertIn("Kick", facts)
        self.assertIn("Person", facts, "their name in the game")

        reply = RepliedTo("bot-1", PlatformId(KICK, BOT_KICK), "TheBot", said[0])
        said = await self.ask("@TheBot and dawnbrand?", "Also a sword.", message_id="m2", reply=reply)
        self.assertEqual(said, ["[AI] Also a sword."])
        self.assertNotIn("@TheBot", self.question())

    async def test_replies_to_others_are_not_questions(self):
        reply = RepliedTo("x", PlatformId(KICK, "66"), "Bob", "[AI] It is a sword.")
        self.assertEqual(await self.say("@Bob lol", reply=reply), [])
        await self.cog.wait_idle()
        self.assertEqual(self.client.requests, [])

    async def test_a_long_answer_fits_kick(self):
        said = await self.ask("!ask tell me everything", "word " * 400)
        self.assertTrue(said)
        self.assertLessEqual(max(map(len, said)), 500)

    async def test_a_banned_chatter_gets_no_answer(self):
        await self.see()
        await self.bans.ban("kick:alice", "-55", ["ask"], added_by="x")
        await self.say("!ask hi")
        await self.cog.wait_idle()
        self.assertEqual(self.client.requests, [])

    async def test_the_chat_log(self):
        await self.link_them()
        await self.say("just chatting", message_id="a")
        await self.say("answer", sender=BOT_KICK, name="TheBot", message_id="b", is_own=True)
        await self.say("hi", sender="66", name="Bob", message_id="c")
        await self.cog.wait_idle()
        for _ in range(100):
            if len(rows := await self.rows(ChatMessage)) >= 3:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(sorted((r.content, str(r.user_id)) for r in rows),
                         [("answer", "-4"), ("hi", "-66"), ("just chatting", str(TWITCH_ID))])

    def test_a_twitch_conversation_is_told_nothing_new(self):
        values = dict(caller_username="alice", caller_user_id="5", caller_role="user", channel_name="town",
                      channel_id="1", is_managed_town=True)
        twitch, kick = AskContext(**values), AskContext(**values, platform=KICK, player_name="Person")
        self.assertNotIn("chat", twitch.as_metadata())
        self.assertNotIn("Kick", json.dumps(twitch.as_metadata()))
        self.assertIn("Kick", json.dumps(kick.as_metadata()))


if __name__ == "__main__":
    unittest.main()
