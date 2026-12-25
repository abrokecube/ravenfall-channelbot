"""Channel rewards on Kick (bot/kick/rewards.py): each redemption pays once and ends settled."""

from __future__ import annotations

import asyncio
import logging
import re
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sqlalchemy.exc import OperationalError

import database.session
from bot.autojoinrefund import ClaimResult
from bot.clients.session import close_session
from bot.cogs import autojoin_refund, redeem_rf
from bot.cogs.autojoin_refund import AutoJoinRefundCog
from bot.cogs.bot import BotStuffCog
from bot.cogs.redeem import RedeemCog
from bot.cogs.redeem_rf import RedeemRFCog
from bot.cogs.testing import TestingCog
from bot.commands.dispatchers import CommandDispatcher, TwitchRedeemDispatcher
from bot.commands.enums import TwitchCustomRewardRedemptionStatus, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import KickMessageEvent, TwitchRedemptionEvent
from bot.commands.global_context import GlobalContext
from bot.gameio import (
    CouldNotSendItemsError, CouldNotSendMessageError, GameTimeoutError, OutOfItemsError, PartialSendError,
    RecipientNotFoundError,
)
from bot.kick import rewards as rewards_module, sending
from bot.kick.api import KickError
from bot.kick.auth import SCOPES
from bot.kick.connection import KickConnection
from bot.kick.rewards import KickRewards, OpenRedemption, load_standard_rewards
from bot.kick.subscriptions import extra_events
from bot.models import RFChannelEvent
from database import kick_rewards as db, utils as db_utils
from database.models import Character, KickRedemption
from tests.fake_kick import FakeKick, KickCase, kick_channel, kick_settings, until
from tests.test_channel_bugfixes import make_town, set_env
from tests.test_identity import DBCase, TWITCH_ID

CREDITS, COINS = "Get 3,000 item credits", "Receive 25,000 coins"
RAID, DUNGEON = "Queue Raid scroll", "Queue Dungeon scroll"
CHAR = "cccccccc-0000-0000-0000-000000000001"
STRANGER = "cccccccc-0000-0000-0000-000000000009"


async def no_setup(_cog):
    """Without the hourly purge."""


class Case(DBCase):
    """A Kick town with the real handlers, connection and database, and a fake game."""

    scopes = SCOPES
    town_settings: dict = {}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        set_env(self, OWNER_TWITCH_USERNAME="owner", KICK_BOT_USER_ID="900")
        for target, name, value in (
            (database.session, "engine", self.engine),
            (sending, "INTERVAL_S", 0),
            (rewards_module, "DB_RETRY", 0),
            (rewards_module, "TELL_STALE_AFTER", 0),
            # The tests look and settle when they want to
            (KickRewards, "_keep_looking", mock.AsyncMock()),
            (KickRewards, "_keep_settling", mock.AsyncMock()),
            (AutoJoinRefundCog, "setup", no_setup),
        ):
            self.enterContext(mock.patch.object(target, name, value))
        # It says each time that it can't read chat without the site
        self.enterContext(mock.patch.object(logging.getLogger("bot.kick.connection"), "level", logging.ERROR))
        self.kick = FakeKick()
        await self.kick.start()
        self.addAsyncCleanup(self.kick.stop)
        self.addAsyncCleanup(close_session)
        self.kick.names["55"] = "Kicker"
        await KickCase.save(self, scopes=self.scopes)
        self.channels = [kick_channel(channel_points_redeems=True, **self.town_settings)]
        self.connection = KickConnection(self.channels, kick_settings(), api=self.kick.api())
        self.connection.start()
        self.addAsyncCleanup(self.connection.stop)

        self.players = [{"id": CHAR, "name": "Hero"}]
        self.scrolls = {"Raid Scroll": 10, "Dungeon Scroll": 10}
        self.town = self.new_town()
        self.manager = SimpleNamespace(
            identities=self.identities, channels=[],
            get_channel=lambda channel_id=None, channel_name=None: self.town if channel_id == "1" else None,
        )
        self.send_coins = mock.AsyncMock()
        self.enterContext(mock.patch.object(redeem_rf, "send_coins", self.send_coins))
        await self.start_bot()
        self.addAsyncCleanup(self.stop_bot)
        await self.add(Character(id=CHAR, twitch_id=-55))

    def new_town(self):
        town = make_town()
        del town.save_scroll_queue
        town.event = RFChannelEvent.RAID  # so that a scroll isn't free
        town.restart_task = None
        town.autojoin_refunds, town.autojoin_refund_daily_limit = True, 0
        town._link = SimpleNamespace(hosted=True, on_kick=True, on_twitch=False, game_connected=lambda _status: True)
        town.middleman_connection_status = None
        town.scroll_queue_failures, town.scroll_queue_hold_until = 0, 0.0
        town.get_players = mock.AsyncMock(side_effect=lambda **_: self.players)
        town.queue_restart = mock.Mock(return_value=object())
        counts = lambda _channel: SimpleNamespace(town=self.scrolls, unread=())
        town.manager.helper_source = SimpleNamespace(scroll_counts=mock.AsyncMock(side_effect=counts))
        return town

    async def start_bot(self):
        self.g_ctx = GlobalContext(kick=self.connection, ravenfall_manager=self.manager)
        self.events = EventManager(self.g_ctx)
        self.events.add_dispatcher(CommandDispatcher())
        self.events.add_dispatcher(TwitchRedeemDispatcher())
        for cog in (RedeemCog, RedeemRFCog, AutoJoinRefundCog, TestingCog, BotStuffCog):
            await self.events.add_cog(cog)
        self.events.cogs["RedeemRFCog"].idle_points.cancel()
        self.rewards = self.g_ctx.kick_rewards = KickRewards(self.g_ctx, self.events, self.channels)
        self.rewards.start()

    async def stop_bot(self):
        with mock.patch.object(rewards_module, "STOP_WAIT", 0.01):
            await self.rewards.stop()

    async def restart(self):
        """The bot stops wherever it is and starts again, with the queue it saved."""
        await self.stop_bot()
        self.connection._receiver._seen._ids.clear()
        self.town = self.new_town()
        await self.town.load_scroll_queue()
        await self.start_bot()

    async def done(self):
        """Waits for the handlers."""
        await until(lambda: not self.rewards._running)

    async def look(self):
        await self.rewards.look("1")
        await self.done()

    async def webhook(self, redemption_id, event_id=None, **changes):
        result = await self.connection._receiver.handle(self.kick.webhook(redemption_id, event_id, **changes))
        await self.done()
        return result

    async def settle(self):
        self.rewards._towns["1"].retry_at = 0
        await self.rewards.settle("1")

    async def row(self, redemption_id="R001") -> KickRedemption:
        return (await self.rows(KickRedemption, KickRedemption.id == redemption_id))[0]

    async def state(self, redemption_id="R001") -> str:
        return (await self.row(redemption_id)).state

    async def chat(self) -> list[str]:
        """What was said since the last call."""
        await asyncio.sleep(0.02)
        await until(lambda: not self.connection._towns["1"].sender._queued)
        said = [text for _channel, text in self.kick.posted]
        self.kick.posted.clear()
        return said

    def add_reward(self, title=CREDITS, cost=1260, **values):
        return self.kick.add_reward(title, cost, **values)


class Once(Case):
    async def test_by_webhook(self):
        redemption = self.kick.redeem(self.add_reward())
        self.assertTrue(await self.webhook(redemption))
        self.assertEqual(await self.credits(-55), 3000)
        self.assertEqual(await self.state(), db.ACCEPT)
        self.assertEqual(self.kick.status(redemption), "pending")
        await self.settle()
        self.assertEqual((await self.state(), self.kick.status(redemption)), (db.ACCEPTED, "accepted"))
        said = await self.chat()
        self.assertEqual(len(said), 1)
        self.assertRegex(said[0], r"^@kicker You have been given 3,000 item credits\. \(ID: \d+\)$")

    async def test_the_same_one_from_everywhere(self):
        redemption = self.kick.redeem(self.add_reward())
        await asyncio.gather(
            self.webhook(redemption, "e1"), self.webhook(redemption, "e2"), self.look(), self.look(),
        )
        await self.webhook(redemption, "e3")
        await self.look()
        await self.restart()
        await self.look()
        await self.webhook(redemption, "e1")
        await self.settle()
        await self.webhook(redemption, "e4")  # Kick saying it's accepted now
        await self.webhook(redemption, "e5", status="pending")  # an old one, much later
        await self.look()
        self.assertEqual(await self.credits(-55), 3000)
        self.assertEqual(len(self.kick.called("accept")), 1)

    async def test_looking_while_the_handler_runs(self):
        """It isn't taken for one that a crash interrupted."""
        redemption = self.kick.redeem(self.add_reward(COINS))
        sending_now, go_on = asyncio.Event(), asyncio.Event()

        async def send_slowly(*_args, **_kwargs):
            sending_now.set()
            await go_on.wait()

        self.send_coins.side_effect = send_slowly
        handling = asyncio.create_task(self.webhook(redemption))
        await asyncio.wait_for(sending_now.wait(), 5)
        await self.rewards.look("1")
        self.assertEqual(await self.state(), db.RUNNING)
        go_on.set()
        await handling
        self.assertEqual(await self.state(), db.ACCEPT)
        self.send_coins.assert_awaited_once()

    async def test_only_one_handler_can_claim_it(self):
        redemption = self.kick.redeem(self.add_reward(COINS))
        with mock.patch.object(self.rewards, "_start_on"):
            await self.webhook(redemption)
        town = self.rewards._towns["1"]
        await asyncio.gather(*(self.rewards._handle(town, redemption) for _ in range(3)))
        await self.rewards._handle(town, redemption)
        self.send_coins.assert_awaited_once()

    async def test_two_different_ones_at_once(self):
        reward = self.add_reward()
        both = [self.kick.redeem(reward), self.kick.redeem(reward)]
        await asyncio.gather(*(self.webhook(x) for x in both))
        self.assertEqual(await self.credits(-55), 6000)

    async def test_the_ones_made_while_the_bot_was_off(self):
        reward = self.add_reward()
        for i in range(5):  # three pages
            self.kick.redeem(reward, age=100 * 3600 + i)
        await self.look()
        self.assertEqual(await self.credits(-55), 15_000)
        await self.settle()
        self.assertEqual({x["status"] for x in self.kick.redemptions.values()}, {"accepted"})
        self.assertEqual(len(self.kick.called("accept")), 1)

    async def test_more_than_kick_settles_at_once(self):
        reward = self.add_reward()
        for _ in range(30):
            self.kick.redeem(reward)
        self.kick.page_size = 100
        await self.look()
        await self.settle()
        self.assertEqual([len(x["ids"]) for x in self.kick.called("accept")], [25, 5])
        self.assertEqual(await self.credits(-55), 90_000)

    async def test_the_real_loops(self):
        await self.stop_bot()
        with (
            mock.patch.object(KickRewards, "_keep_looking", REAL_LOOKING),
            mock.patch.object(KickRewards, "_keep_settling", REAL_SETTLING),
            mock.patch.object(rewards_module, "FIRST_POLL_AFTER", 0),
        ):
            await self.start_bot()
            redemption = self.kick.redeem(self.add_reward())
            self.rewards._towns["1"].look.set()
            await until(lambda: self.kick.status(redemption) == "accepted")
            await self.stop_bot()

    async def test_kick_down_when_the_webhook_comes(self):
        redemption = self.kick.redeem(self.add_reward())
        self.kick.answers["redemptions"] = [(500, {})]
        with self.assertLogs("bot.kick.rewards", "WARNING"):
            self.assertTrue(await self.webhook(redemption))
        self.assertEqual(await self.credits(-55), 0)
        await self.look()
        self.assertEqual(await self.credits(-55), 3000)

    async def test_an_expired_token(self):
        redemption = self.kick.redeem(self.add_reward())
        self.kick.access_tokens.clear()
        await self.webhook(redemption)
        self.assertEqual(await self.credits(-55), 3000)


REAL_LOOKING, REAL_SETTLING = KickRewards._keep_looking, KickRewards._keep_settling


class Who(Case):
    async def test_a_linked_user(self):
        await self.link()
        await self.webhook(self.kick.redeem(self.add_reward()))
        self.assertEqual((await self.credits(TWITCH_ID), await self.raw_credits(-55)), (3000, 0))
        self.assertEqual((await self.row()).user_id, str(TWITCH_ID))

    async def test_linked_while_it_was_waiting(self):
        redemption = self.kick.redeem(self.add_reward())
        async with self.rewards._lanes["1", "redeem_credits"]:
            waiting = asyncio.create_task(self.webhook(redemption))
            while not await self.rows(KickRedemption):
                await asyncio.sleep(0.01)
            await self.link()
        await waiting
        self.assertEqual((await self.credits(TWITCH_ID), await self.raw_credits(-55)), (3000, 0))

    async def test_the_number_of_a_twitch_user(self):
        """Kick user 777 has nothing to do with Twitch user 777."""
        await self.webhook(self.kick.redeem(self.add_reward(), 777))
        self.assertEqual((await self.credits(777), await self.credits(-777)), (0, 3000))

    async def test_lurking_gives_its_cost(self):
        reward = self.add_reward("Lurking!", 5)
        for _ in range(2):
            await self.webhook(self.kick.redeem(reward))
        self.assertEqual(await self.credits(-55), 10)
        self.assertEqual(await self.chat(), ["Thanks for lurking!"])

    async def test_a_name_from_kick_when_only_the_id_is_known(self):
        self.players = []
        self.add_reward(COINS)
        self.kick.redeem("W1")
        await self.look()
        self.assertEqual((await self.row()).login, "kicker")

    async def test_banned_users_can_redeem_as_on_twitch(self):
        with mock.patch.object(type(self.g_ctx.command_bans), "find", side_effect=AssertionError):
            await self.webhook(self.kick.redeem(self.add_reward()))
        self.assertEqual(await self.credits(-55), 3000)


class Coins(Case):
    async def redeem(self):
        redemption = self.kick.redeem(self.add_reward(COINS, 260))
        await self.webhook(redemption)
        await self.settle()
        return self.kick.status(redemption)

    async def test_they_go_to_the_redeemers_player(self):
        self.players.insert(0, {"id": STRANGER, "name": "Kicker"})  # who only has their Kick name
        self.assertEqual(await self.redeem(), "accepted")
        self.send_coins.assert_awaited_once()
        self.assertEqual(self.send_coins.await_args.args, ("Hero", self.town, 25_000))
        self.assertEqual(await self.chat(), [
            "Sending 25,000 coins to Hero...", "@kicker 25,000 coins have been sent to Hero.",
        ])

    async def test_nothing_is_sent_and_the_points_go_back(self):
        stranger = {"id": STRANGER, "name": "Kicker"}
        for name, players in {
            "not playing": [], "only somebody with their name": [stranger], "the game doesn't answer": None,
            "two with one name": [{"id": CHAR, "name": "Hero"}, {"id": STRANGER, "name": "hero"}],
        }.items():
            with self.subTest(name), self.assertLogs("bot.commands", "ERROR"):
                self.players = players
                self.assertEqual(await self.redeem(), "rejected")
                said = await self.chat()
                self.assertEqual(len(said), 1)
                self.assertTrue(said[0].startswith("❌") and said[0].endswith("(Points refunded)"), said)
        self.send_coins.assert_not_awaited()

    async def test_the_game_is_gone(self):
        self.town.link.game_connected = lambda _status: False
        with self.assertLogs("bot.commands", "ERROR"):
            self.assertEqual(await self.redeem(), "rejected")
        self.send_coins.assert_not_awaited()

    async def test_refunded_when_the_game_said_no(self):
        for error in (OutOfItemsError("x"), RecipientNotFoundError("x"), CouldNotSendItemsError("x")):
            with self.subTest(repr(error)), self.assertLogs(level="ERROR"):
                self.send_coins.side_effect = error
                self.assertEqual(await self.redeem(), "rejected")
                self.assertIn("(Points refunded)", (await self.chat())[-1])

    async def test_some_arrived(self):
        for error in (PartialSendError("ran out", 10_000), RecipientNotFoundError("left", 10_000)):
            with self.subTest(repr(error)), self.assertLogs(level="ERROR"):
                self.send_coins.side_effect = error
                self.assertEqual(await self.redeem(), "accepted")
                self.assertIn("10,000 of your 25,000 coins, so your points weren't refunded", (await self.chat())[-1])
        self.assertIn("only 10,000", (await self.row()).note)

    async def test_nobody_knows_if_they_arrived(self):
        for error in (GameTimeoutError("x"), CouldNotSendMessageError("x"), ValueError("x")):
            with self.subTest(repr(error)), self.assertLogs(level="ERROR"):
                self.send_coins.side_effect = error
                self.assertEqual(await self.redeem(), "pending")
                self.assertIn("I can't tell if you got your coins. @owner", (await self.chat())[-1])
        self.send_coins.side_effect = None
        await self.restart()
        await self.look()
        self.assertEqual(self.send_coins.await_count, 3)
        self.assertEqual(await self.state(), db.OPEN)

    async def test_a_person_decides_about_an_open_one(self):
        self.send_coins.side_effect = GameTimeoutError("x")
        with self.assertLogs(level="ERROR"):
            await self.redeem()
            await self.redeem()
        self.kick.redemptions["R001"]["status"] = "rejected"
        await self.webhook("R001", "later")
        self.assertEqual(await self.state("R001"), db.REJECTED)
        self.kick.redemptions["R002"]["status"] = "accepted"
        await self.look()  # its webhook got lost
        self.assertEqual(await self.state("R002"), db.ACCEPTED)
        self.assertEqual(self.send_coins.await_count, 2)

    async def test_the_database_fails_after_they_were_sent(self):
        """They got their coins, so whatever fails then must not refund them."""
        broken = [True]
        move = db.move

        async def fail(session, redemption_id, before, state, note=""):
            if state in (db.ACCEPT, db.REJECT) and broken:
                raise OperationalError("x", {}, Exception("locked"))
            return await move(session, redemption_id, before, state, note)

        redemption = self.kick.redeem(self.add_reward(COINS))
        with mock.patch.object(rewards_module.db, "move", fail), mock.patch.object(db, "move", fail):
            with self.assertLogs(level="ERROR"):
                await self.webhook(redemption)
            self.assertEqual(await self.state(), db.RUNNING)
        with self.assertLogs("bot.kick.rewards", "ERROR"):
            await self.look()
        self.assertEqual((await self.state(), self.kick.status(redemption)), (db.OPEN, "pending"))
        self.send_coins.assert_awaited_once()


class Crashes(Case):
    async def stop_during(self, redemption, target, name):
        """The bot goes away when it gets to `target.name`, and comes back."""
        reached = asyncio.Event()

        async def hang(*_args, **_kwargs):
            reached.set()
            await asyncio.Event().wait()

        with mock.patch.object(target, name, hang):
            await self.connection._receiver.handle(self.kick.webhook(redemption))
            await asyncio.wait_for(reached.wait(), 5)
            await self.restart()

    async def test_before_the_handler(self):
        redemption = self.kick.redeem(self.add_reward())
        await self.stop_during(redemption, KickRewards, "_handle")
        self.assertEqual(await self.state(), db.NEW)
        await self.look()
        self.assertEqual(await self.credits(-55), 3000)

    async def test_while_giving_credits(self):
        redemption = self.kick.redeem(self.add_reward())
        await self.stop_during(redemption, redeem_rf, "add_credits")
        self.assertEqual(await self.state(), db.RUNNING)
        with self.assertLogs("bot.kick.rewards", "WARNING"):
            await self.look()
        await self.settle()
        self.assertEqual((await self.credits(-55), self.kick.status(redemption)), (0, "rejected"))
        self.assertIn("Your points were refunded", (await self.chat())[-1])

    async def test_after_giving_credits(self):
        redemption = self.kick.redeem(self.add_reward())
        await self.stop_during(redemption, OpenRedemption, "finish")
        await self.look()
        await self.settle()
        self.assertEqual((await self.credits(-55), self.kick.status(redemption)), (3000, "accepted"))

    async def test_while_sending_coins(self):
        redemption = self.kick.redeem(self.add_reward(COINS))
        await self.stop_during(redemption, redeem_rf, "send_coins")
        with self.assertLogs("bot.kick.rewards", "ERROR"):
            await self.look()
        await self.settle()
        self.assertEqual((await self.state(), self.kick.status(redemption)), (db.OPEN, "pending"))
        self.assertIn("@owner", (await self.chat())[-1])
        await self.look()
        self.assertEqual(await self.chat(), [])
        self.send_coins.assert_not_awaited()

    async def test_after_kick_was_told(self):
        """The answer to "accept" is lost with the bot: asking again changes nothing."""
        redemption = self.kick.redeem(self.add_reward())
        await self.webhook(redemption)
        self.kick.redemptions[redemption]["status"] = "accepted"
        await self.restart()
        await self.look()
        await self.settle()
        self.assertEqual(await self.state(), db.ACCEPTED)
        self.assertEqual(await self.credits(-55), 3000)


class Settling(Case):
    async def refunded(self):
        redemption = self.kick.redeem(self.add_reward("Test error redeem"))
        with self.assertLogs("bot.commands", "ERROR"):
            await self.webhook(redemption)
        self.assertEqual(await self.chat(), ["❌ boom i exploded. (Points refunded)"])
        return redemption

    async def test_a_handler_that_raises(self):
        redemption = await self.refunded()
        await self.settle()
        self.assertEqual((await self.state(), self.kick.status(redemption)), (db.REJECTED, "rejected"))

    async def test_a_handler_that_decides_nothing(self):
        redemption = self.kick.redeem(self.add_reward("Test redeem"))
        self.kick.redemptions[redemption]["user_input"] = "hi"
        await self.webhook(redemption)
        await self.settle()
        self.assertEqual(self.kick.status(redemption), "accepted")
        self.assertEqual(await self.chat(), ["@kicker Test redeem text: hi"])

    async def test_kick_fails_until_it_works(self):
        redemption = await self.refunded()
        self.kick.answers["reject"] = [
            (500, {}), (429, {}, {"Retry-After": "120"}), (400, {"message": "no"}),
            (200, {"data": [{"id": redemption, "reason": "UNKNOWN"}]}),
        ]
        with self.assertLogs("bot.kick.rewards", "WARNING"):
            for _ in range(4):
                await self.settle()
                self.assertEqual(await self.state(), db.REJECT)
                self.assertGreater(self.rewards._towns["1"].retry_at, time.monotonic())
        await self.restart()
        await self.settle()
        self.assertEqual((await self.state(), self.kick.status(redemption)), (db.REJECTED, "rejected"))

    async def test_kick_never_does_it(self):
        redemption = await self.refunded()
        self.kick.answers["reject"] = [(400, {"message": "no"})] * 20
        with self.assertLogs("bot.kick.rewards", "ERROR"):
            for _ in range(rewards_module.MAX_ATTEMPTS):
                await self.settle()
        self.assertEqual((await self.state(), self.kick.status(redemption)), (db.OPEN, "pending"))
        self.assertIn("@owner I couldn't refund a reward", (await self.chat())[-1])

    async def test_one_bad_apple(self):
        reward = self.add_reward()
        ids = [self.kick.redeem(reward) for _ in range(3)]
        await self.look()
        self.kick.answers["accept"] = [(400, {}), None, (400, {})]
        with self.assertLogs("bot.kick.rewards", "WARNING"):
            await self.settle()
        self.assertEqual([await self.state(x) for x in ids], [db.ACCEPTED, db.ACCEPT, db.ACCEPTED])

    async def test_a_person_was_faster(self):
        redemption = await self.refunded()
        self.kick.redemptions[redemption]["status"] = "accepted"
        with self.assertLogs("bot.kick.rewards", "WARNING") as logs:
            await self.settle()
        self.assertEqual(await self.state(), db.ACCEPTED)
        self.assertIn("should be rejected, but somebody accepted it on Kick", logs.output[0])

    async def test_a_login_without_the_scope(self):
        redemption = await self.refunded()
        login = self.connection.login_of("1")
        login._saved = SimpleNamespace(**{**login._saved.__dict__, "scopes": ("user:read", "chat:write")})
        with self.assertLogs("bot.kick.rewards", "WARNING") as logs:
            await self.settle()
        self.assertIn("channel:rewards:write is missing", logs.output[0])
        self.assertEqual((await self.state(), self.kick.status(redemption)), (db.REJECT, "pending"))
        with self.assertRaisesRegex(KickError, "may not manage"):
            await self.rewards.rewards("1")


class WhichOnes(Case):
    async def test_old_ones_are_refunded(self):
        for title, age, status in (
            ("Restart Ravenfall", 200, "accepted"), ("Restart Ravenfall", 400, "rejected"),
            (RAID, 1200, "pending"), (RAID, 2000, "rejected"),
            (COINS, 23 * 3600, "accepted"), (COINS, 25 * 3600, "rejected"), (CREDITS, 9999 * 3600, "accepted"),
        ):
            with self.subTest(title, age=age):
                redemption = self.kick.redeem(self.add_reward(title), age=age)
                with self.assertLogs("bot.kick.rewards", "INFO"):
                    await self.look()
                await self.settle()
                self.assertEqual(self.kick.status(redemption), status)
        self.town.queue_restart.assert_called_once()
        self.assertEqual(sum("in time, so the points were refunded: @kicker" in x for x in await self.chat()), 3)

    async def test_many_old_ones_are_one_message(self):
        reward = self.add_reward("Restart Ravenfall")
        for _ in range(3):
            self.kick.redeem(reward, age=9999)
        with (mock.patch.object(self.rewards, "_later") as later,
              self.assertLogs("bot.kick.rewards", "WARNING")):
            await self.look()
        later.call_args.args[1]()
        self.assertEqual(later.call_count, 1)
        await until(lambda: self.kick.posted)
        said = await self.chat()
        self.assertEqual((len(said), said[0].count("@kicker")), (1, 3))

    async def test_rewards_nothing_handles(self):
        redemption = self.kick.redeem(self.add_reward("Hydrate"))
        await self.webhook(redemption)
        await self.look()
        await self.settle()
        self.assertEqual((await self.rows(KickRedemption), self.kick.status(redemption)), ([], "pending"))
        self.assertEqual(await self.chat(), [])

    async def test_rewards_made_by_hand(self):
        reward = self.add_reward(ours=False)
        with self.assertLogs("bot.kick.rewards", "WARNING") as logs:
            for _ in range(2):
                await self.webhook(self.kick.redeem(reward))
            await self.look()
        self.assertEqual(len(logs.output), 1)
        self.assertEqual((await self.credits(-55), await self.rows(KickRedemption)), (0, []))
        self.assertEqual(len(await self.chat()), 1)

    async def test_accepted_or_rejected_by_a_person_while_the_bot_was_off(self):
        reward = self.add_reward()
        for status in ("accepted", "rejected"):
            await self.webhook(self.kick.redeem(reward, status=status))
            # The webhook is from before that
            await self.webhook(self.kick.redeem(reward, status=status), status="pending")
        self.assertEqual((await self.credits(-55), await self.rows(KickRedemption)), (0, []))

    async def test_a_reward_that_skips_the_queue(self):
        reward = self.add_reward(should_redemptions_skip_request_queue=True)
        with self.assertLogs("bot.kick.rewards", "WARNING"):
            await self.webhook(self.kick.redeem(reward))
        self.assertEqual(await self.credits(-55), 3000)
        self.players = []
        reward = self.add_reward(COINS, should_redemptions_skip_request_queue=True)
        with self.assertLogs(level="WARNING"):
            await self.webhook(self.kick.redeem(reward))
        self.assertEqual(await self.state("R002"), db.ACCEPTED)
        self.assertNotIn("refunded", (await self.chat())[-1])
        await self.settle()
        self.assertEqual(self.kick.called("reject"), [])

    async def test_a_skipping_one_comes_again_if_kick_was_down(self):
        redemption = self.kick.redeem(self.add_reward(should_redemptions_skip_request_queue=True))
        self.kick.answers["redemptions"] = [(500, {})]
        with self.assertLogs("bot.kick.receiver", "ERROR"):
            self.assertFalse(await self.webhook(redemption))
        with self.assertLogs("bot.kick.rewards", "WARNING"):
            self.assertTrue(await self.webhook(redemption))
        self.assertEqual(await self.credits(-55), 3000)

    async def test_restarts(self):
        self.town.queue_restart.return_value = None
        await self.webhook(self.kick.redeem(self.add_reward("Restart Ravenfall")))
        self.assertEqual(await self.chat(), ["A restart is already scheduled!"])
        await self.webhook(self.kick.redeem(self.add_reward("Restart RavenBot")))
        self.assertEqual(await self.chat(), ["This town uses the hosted RavenBot, which I can't restart."])
        self.town.restart_ravenbot.assert_not_awaited()
        self.assertEqual([await self.state("R001"), await self.state("R002")], [db.REJECT, db.REJECT])

    async def test_auto_join_refunds(self):
        redemption = self.kick.redeem(self.add_reward("Claim auto join refund"))
        claim = mock.AsyncMock(return_value=ClaimResult(100, mock.Mock(unclaimed=0), 1, 1, 0))
        with (mock.patch.object(autojoin_refund.autojoinrefund, "claim", claim),
              mock.patch.object(autojoin_refund.autojoinrefund, "sent_text", return_value="Sent 100 coins."),
              mock.patch.object(autojoin_refund, "send_coins", self.send_coins)):
            await self.webhook(redemption)
            self.assertEqual(claim.await_args.args[:2], ("-55", "1"))
            await claim.await_args.args[2](100)
        self.assertEqual(self.send_coins.await_args.args[0], "Hero")
        self.assertEqual((await self.state(), await self.chat()), (db.ACCEPT, ["@kicker Sent 100 coins."]))
        self.players = []
        await self.webhook(self.kick.redeem("W1"))
        self.assertEqual(await self.state("R002"), db.REJECT)
        self.assertTrue((await self.chat())[0].endswith("Your points were refunded."))

    async def test_forgetting_old_ones(self):
        reward = self.add_reward()
        for _ in range(3):
            await self.webhook(self.kick.redeem(reward))
        async with self.session() as session:
            await db.move(session, "R001", db.ACCEPT, db.ACCEPTED)
            await db.move(session, "R002", db.ACCEPT, db.OPEN)
        with mock.patch.object(db, "utcnow", return_value=db.utcnow() + timedelta(days=91)):
            async with self.session() as session:
                await db.purge(session)
        self.assertEqual(sorted(x.id for x in await self.rows(KickRedemption)), ["R002", "R003"])


class Scrolls(Case):
    async def queue(self, title=RAID):
        redemption = self.kick.redeem(self.add_reward(title, 10))
        await self.webhook(redemption)
        return redemption

    async def saved(self):
        async with self.session() as session:
            return await db_utils.get_scroll_queue(session, "1")

    async def test_used(self):
        redemption = await self.queue()
        self.assertEqual((await self.state(), len(self.town.scroll_queue)), (db.QUEUED, 1))
        self.assertEqual((await self.saved())[0]["platform"], "kick")
        await self.look()
        self.assertEqual(await self.state(), db.QUEUED)
        await self.town._finish_queued_scroll(self.town.scroll_queue[0], RFChannelEvent.RAID)
        await self.settle()
        self.assertEqual((self.kick.status(redemption), await self.saved()), ("accepted", []))

    async def test_across_a_restart(self):
        redemptions = [await self.queue(), await self.queue(DUNGEON)]
        await self.restart()
        await self.look()
        self.assertEqual(len(self.town.scroll_queue), 2)
        await self.town._finish_queued_scroll(self.town.scroll_queue[0], RFChannelEvent.RAID)
        await self.restart()
        await self.town._drop_queued_scroll(self.town.scroll_queue[0], "Gone{refunded}.")
        self.town.send_chat_message.assert_awaited_with("Gone and refunded it.", ignore_error=True)
        await self.settle()
        self.assertEqual([self.kick.status(x) for x in redemptions], ["accepted", "rejected"])

    async def test_two_at_once_for_the_last_scroll(self):
        self.scrolls["Raid Scroll"] = 1
        counting = most = 0

        async def count_slowly(_channel):
            nonlocal counting, most
            counting += 1
            most = max(most, counting)
            await asyncio.sleep(0.02)
            counting -= 1
            return SimpleNamespace(town=self.scrolls, unread=())

        self.town.manager.helper_source.scroll_counts = count_slowly
        ids = [self.kick.redeem(self.add_reward(RAID)) for _ in range(2)]
        with self.assertLogs("bot.commands", "ERROR"):
            await asyncio.gather(*(self.webhook(x) for x in ids))
        self.assertEqual(most, 1)
        self.assertEqual(sorted([await self.state(x) for x in ids]), [db.QUEUED, db.REJECT])

    async def test_a_cleared_queue(self):
        redemptions = [await self.queue() for _ in range(2)]
        await self.town.remove_scrolls_from_queue(0)
        await self.settle()
        self.assertEqual({self.kick.status(x) for x in redemptions}, {"rejected"})

    async def test_the_first_one_is_free(self):
        self.town.event = RFChannelEvent.NONE
        redemption = await self.queue()
        await self.settle()
        self.assertEqual((self.kick.status(redemption), len(self.town.scroll_queue)), ("rejected", 1))
        self.assertIsNone(self.town.scroll_queue[0].reward_redemption_id)

    async def test_two_at_once_on_an_empty_queue(self):
        """Only one of them is free, also when they are different scrolls."""
        self.town.event = RFChannelEvent.NONE
        ids = [self.kick.redeem(self.add_reward(x)) for x in (RAID, DUNGEON)]
        await asyncio.gather(*(self.webhook(x) for x in ids))
        self.assertEqual(sorted([await self.state(x) for x in ids]), [db.QUEUED, db.REJECT])

    async def test_no_room_and_no_stock(self):
        self.scrolls["Raid Scroll"] = 0
        with self.assertLogs("bot.commands", "ERROR"):
            await self.queue()
        self.assertEqual(await self.chat(), ["❌ We are out of raid scrolls. (Points refunded)"])
        for _ in range(2):
            await self.queue(DUNGEON)
        await self.chat()
        with self.assertLogs("bot.commands", "ERROR"):
            await self.queue(DUNGEON)
        self.assertEqual(
            await self.chat(), ["❌ The queue does not have enough space for a Dungeon Scroll. (Points refunded)"])
        self.assertEqual([await self.state("R001"), await self.state("R004")], [db.REJECT, db.REJECT])

    async def test_the_queue_cannot_be_saved(self):
        with (mock.patch.object(db_utils, "update_scroll_queue", mock.AsyncMock(side_effect=ValueError)),
              self.assertLogs("bot.commands", "ERROR")):
            await self.queue()
        self.assertEqual((len(self.town.scroll_queue), await self.state()), (0, db.REJECT))

    async def test_stopped_while_the_queue_is_saved(self):
        reached = asyncio.Event()

        async def hang(*_args):
            reached.set()
            await asyncio.Event().wait()

        redemption = self.kick.redeem(self.add_reward(RAID))
        with mock.patch.object(db_utils, "update_scroll_queue", hang):
            await self.connection._receiver.handle(self.kick.webhook(redemption))
            await asyncio.wait_for(reached.wait(), 5)
            await self.restart()
        self.assertEqual(len(self.town.scroll_queue), 0)
        with self.assertLogs("bot.kick.rewards", "WARNING"):
            await self.look()
        self.assertEqual(await self.state(), db.REJECT)

    async def test_refunded_by_a_person(self):
        first, second = await self.queue(), await self.queue()
        self.town.scroll_in_use = self.town.scroll_queue[0]
        for redemption in (first, second):
            self.kick.redemptions[redemption]["status"] = "rejected"
            await self.webhook(redemption, f"again-{redemption}")
        self.assertEqual([x.reward_redemption_id for x in self.town.scroll_queue], [first])
        await self.settle()
        self.assertEqual([await self.state(x) for x in (first, second)], [db.QUEUED, db.REJECTED])

    async def test_a_lost_one_is_for_a_person(self):
        await self.queue()
        async with self.session() as session:
            await db_utils.update_scroll_queue(session, "1", [])
        with self.assertLogs("bot.kick.rewards", "ERROR"):
            await self.look()
        self.assertEqual(await self.state(), db.OPEN)

    async def test_a_twitch_one_is_as_it_was(self):
        ctx = SimpleNamespace(data=SimpleNamespace(id="redemption", reward=SimpleNamespace(id="reward")))
        await self.town.add_scroll_to_queue("raid", ctx)
        self.assertEqual(await self.saved(), [{
            "scroll": 1, "reward_id": "reward", "reward_redemption_id": "redemption", "user_id": None, "credits_spent": 0,
        }])
        twitch = self.town.manager.twitches["1"] = mock.Mock(update_redemption_status=mock.AsyncMock())
        await self.restart()
        self.town.manager.twitches["1"] = twitch
        await self.town._finish_queued_scroll(self.town.scroll_queue[0], RFChannelEvent.RAID)
        twitch.update_redemption_status.assert_awaited_once_with(
            "1", "reward", "redemption", TwitchCustomRewardRedemptionStatus.FULFILLED)


class Commands(Case):
    async def say(self, text, *roles):
        event = KickMessageEvent(
            kick=self.connection, data=mock.Mock(), text=text, id="m", author_login="mod", author_name="Mod",
            author_id="-7", author_roles=set(roles or [UserRole.MODERATOR]), room_name="town", room_id="1",
            bot_user_login="@bot", bot_user_name="@Bot", bot_user_id="-900",
        )
        await self.events.process_event(event)
        return " ".join(await self.chat())

    async def test_create_one(self):
        self.assertEqual(
            await self.say('!createreward "Get 100 item credits" 40 "Some credits"'),
            'Created the reward "Get 100 item credits" for 40 points.')
        reward = self.kick.rewards["W1"]
        self.assertEqual((reward["title"], reward["cost"], reward["description"]), ("Get 100 item credits", 40, "Some credits"))
        self.assertFalse(reward["should_redemptions_skip_request_queue"])
        self.assertIn("I do nothing when it's redeemed", await self.say("!createreward Hydrate 5"))
        with self.assertLogs("bot.commands", "ERROR"):
            self.assertIn("There's already a reward", await self.say("!createreward HYDRATE 5"))
        self.assertEqual(len(self.kick.rewards), 2)

    async def test_what_kick_does_not_allow(self):
        with self.assertLogs("bot.commands", "ERROR"):
            for text, problem in (
                (f"!createreward {'x' * 51} 5", "50 characters in a title"), ("!createreward x 0", "at least 1 point"),
                (f"!createreward x 5 {'x' * 201}", "200 characters in a description"),
            ):
                self.assertIn(problem, await self.say(text))
            self.assertEqual(self.kick.called("create reward"), [])
            self.kick.answers["create reward"] = [(500, {}), (400, {"message": "bad"})]
            self.assertIn("didn't say if it created", await self.say("!createreward x 5"))
            self.assertIn("didn't create \"x\"", await self.say("!createreward x 5"))
            for i in range(50):
                self.add_reward(f"R{i}")
            self.assertIn("Kick allows 50", await self.say("!createreward x 5"))
            self.assertIn("permission", await self.say("!createrewards confirm", UserRole.USER))

    async def test_the_standard_set(self):
        self.add_reward("get 3,000 item credits")
        said = await self.say("!createrewards")
        cost = next(x.cost for x in load_standard_rewards() if x.title == COINS)
        self.assertIn(f"{COINS} ({cost:,})", said)
        self.assertIn("Already there: Get 3,000 item credits.", said)
        self.assertNotIn("auto join", said)  # the town doesn't have those
        self.assertEqual(len(self.kick.rewards), 1)

        self.kick.answers["create reward"] = [None, None, (500, {})]
        with self.assertLogs("bot.commands", "ERROR"):
            self.assertIn("Created 2 of", await self.say("!createrewards confirm"))
        self.assertIn("Created", await self.say("!createrewards confirm"))
        titles = [x["title"].lower() for x in self.kick.rewards.values()]
        self.assertEqual(len(titles), len(set(titles)))
        expected = {x.title.lower() for x in load_standard_rewards() if not x.only_with}
        self.assertEqual(set(titles), expected)
        self.assertIn("nothing to create", await self.say("!createrewards confirm"))

    async def test_nothing_is_made_at_the_start(self):
        await self.look()
        await self.settle()
        for name in ("create reward", "change reward"):
            self.assertEqual(self.kick.called(name), [])

    async def test_update_and_delete(self):
        reward = self.add_reward()
        theirs = self.add_reward("Other", ours=False)
        api = self.kick.api()
        self.assertTrue((await api.update_reward("access-0", reward, is_paused=True)).paused)
        await api.delete_reward("access-0", reward)
        self.assertNotIn(reward, self.kick.rewards)
        with self.assertRaises(KickError):
            await api.delete_reward("access-0", theirs)


class StandardSet(unittest.TestCase):
    def test_every_reward_has_a_handler(self):
        """And each handler that belongs in the set, one there or in its comments."""
        dispatcher = TwitchRedeemDispatcher()
        manager = SimpleNamespace(global_context=None, dispatchers={dispatcher._id: dispatcher})
        with mock.patch.object(RedeemRFCog, "idle_points"):
            for cog in (RedeemRFCog, AutoJoinRefundCog):
                for listener in cog(manager).listeners if cog is not RedeemRFCog else self.listeners(cog, manager):
                    dispatcher.add_listener(listener)
        for reward in load_standard_rewards():
            self.assertEqual(len(dispatcher.handlers_for(reward.title)), 1, reward.title)
        self.assertEqual(dispatcher.handlers_for("Hydrate"), [])

    @staticmethod
    def listeners(cog, manager):
        from bot.commands.cog import Cog
        made = cog.__new__(cog)
        Cog.__init__(made, manager)
        return made.listeners

    def test_mistakes_in_the_file(self):
        for text, problem in (
            ("", "list"), ("- title: x", "a title and a cost"), ("- {title: x, cost: 0}", "at least 1"),
            ("- {title: x, cost: yes}", "a title and a cost"), ("- {title: x, cost: 1}\n- {title: X, cost: 1}", "twice"),
            ("- {title: x, cost: 1, only_with: nope}", "no setting"), ("- [", "can't be read"),
        ):
            with self.subTest(text), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "rewards.yaml"
                path.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, re.escape(problem)):
                    load_standard_rewards(path)

    def test_only_towns_with_rewards_subscribe(self):
        self.assertEqual(extra_events(kick_channel()), ())
        self.assertEqual(extra_events(kick_channel(channel_points_redeems=True)), (("channel.reward.redemption.updated", 1),))


class Off(Case):
    async def test_a_town_without_rewards(self):
        await self.stop_bot()
        self.channels[:] = [kick_channel()]
        await self.start_bot()
        self.assertEqual((self.rewards._loops, self.rewards._towns), ([], {}))
        redemption = self.kick.redeem(self.add_reward())
        with self.assertLogs("bot.kick.receiver", "WARNING"):
            await self.webhook(redemption)
        self.assertEqual(await self.credits(-55), 0)

    async def test_without_kick(self):
        await self.stop_bot()
        off = KickConnection([kick_channel(channel_points_redeems=True)], kick_settings(kick_enabled=False))
        off.start()
        self.g_ctx.kick = off
        rewards = KickRewards(self.g_ctx, self.events, self.channels)
        rewards.start()
        self.assertEqual(rewards._loops, [])
        with self.assertRaises(KickError):
            await rewards.rewards("1")
        await rewards.stop()


class OnTwitch(Case):
    """Twitch's redeems do what they did before Kick's."""

    def setUp(self):
        self.said: list[str] = []

    async def redeem(self, title, cost=10):
        twitch = mock.Mock(update_redemption_status=mock.AsyncMock())
        twitch.send_chat_message = mock.AsyncMock(side_effect=lambda _room, _bot, text, _reply: self.said.append(text))
        data = SimpleNamespace(
            id="redemption", status="unfulfilled", user_id="777", user_login="viewer", broadcaster_user_id="1",
            reward=SimpleNamespace(id="reward", title=title, cost=cost),
        )
        await self.events.process_event(TwitchRedemptionEvent(
            data=data, text="", id="redemption", author_login="viewer", author_name="Viewer", author_id="777",
            author_roles={UserRole.USER}, room_name="town", room_id="1", bot_user_id="3", bot_user_login="bot",
            bot_user_name="Bot", bot_twitch=mock.Mock(), channel_twitch=twitch, twitch_chat=mock.AsyncMock(),
            redeem_name=title, redeem_id="reward", redeem_cost=cost,
        ))
        self.assertEqual(await self.rows(KickRedemption), [])
        return [x.args[-1].value for x in twitch.update_redemption_status.await_args_list]

    async def test_credits(self):
        self.assertEqual(await self.redeem(CREDITS), ["FULFILLED"])
        self.assertEqual(await self.redeem("lurking", 5), ["FULFILLED"])
        self.assertEqual(await self.credits(777), 3005)
        self.assertRegex(self.said[0], r"^You have been given 3,000 item credits\. \(ID: \d+\)$")
        self.assertEqual(self.said[1], "Thanks for lurking!")

    async def test_coins(self):
        self.town._link = SimpleNamespace(on_kick=False, on_twitch=True, hosted=False)
        self.assertEqual(await self.redeem(COINS), ["FULFILLED"])
        self.assertEqual(self.send_coins.await_args.args, ("viewer", self.town, 25_000))
        self.assertEqual(self.said, ["Sending 25,000 coins to viewer..."])
        with self.assertLogs(level="ERROR"):
            for error, statuses in (
                (OutOfItemsError("x"), ["CANCELED"]), (GameTimeoutError("x"), ["CANCELED"]),
                (RecipientNotFoundError("x", 5), ["CANCELED"]), (PartialSendError("x", 5), []), (ValueError(), ["CANCELED"]),
            ):
                self.send_coins.side_effect = error
                self.assertEqual(await self.redeem(COINS), statuses, repr(error))

    async def test_others(self):
        self.assertEqual(await self.redeem("Restart Ravenfall"), ["FULFILLED"])
        self.assertEqual(await self.redeem("Restart RavenBot"), ["CANCELED"])
        self.assertEqual(await self.redeem("Test redeem"), [])
        self.assertEqual(await self.redeem(RAID), [])
        self.said.clear()
        with self.assertLogs("bot.commands", "ERROR"):
            self.assertEqual(await self.redeem("Test error redeem"), ["CANCELED"])
        self.assertEqual(self.said, ["❌ boom i exploded. (Points refunded)"])


if __name__ == "__main__":
    unittest.main()
