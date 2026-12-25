"""Run with: python -m unittest tests.test_control

Tests for the !control cog: target validation, safe sender flags, !inspect
sender_name routing, !duel find_user lookup, no cooldown, per-character lock,
gift_lock serialization, admin kill switch (global and per-town), and
control_logs database persistence.
"""

import asyncio
from contextlib import asynccontextmanager
import json
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot import gameio, gifting
from bot.cogs import control
from bot.cogs.control import ControlCog
from bot.commands.bans import CommandBans
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import TwitchMessageEvent
from bot.commands.global_context import GlobalContext
from bot.gamecommands import minimal_user
from bot.gamecommands import parsers
from bot.gameio import CouldNotSendMessageError, GameTimeoutError, RavenfallResponse
from database.models import Base, ControlLog, SenderData
from database.utils import get_recent_control_logs
from tests.test_channel_bugfixes import set_env
from tests.async_case import AsyncTestCase
from bot.townlink import TownLink
from tests.fake_multichat import multichat_source


class FakeTown:
    def __init__(self, channel_id="100", channel_name="town1"):
        self.channel_id = channel_id
        self.channel_name = channel_name
        self.middleman_connection_id = f"conn-{channel_id}"
        self.players = ["ownerchar", "stock1", "stock2", "bob", "stranger", "unseen"]
        self.query_error = False
        self.on_twitch = True
        self.link = TownLink(self.middleman_connection_id)

    async def get_players(self):
        if self.query_error:
            return None
        return [{"name": name} for name in self.players]


class FakeManager:
    def __init__(self, *towns):
        self.channels = list(towns)

    def get_channel(self, *, channel_name=None, channel_id=None):
        for ch in self.channels:
            if channel_name and ch.channel_name.lower() == channel_name.lower():
                return ch
            if channel_id and str(ch.channel_id) == str(channel_id):
                return ch
        return None


def make_item(name: str):
    return SimpleNamespace(id=f"id-{name.lower().replace(' ', '-')}", name=name)


FAKE_ITEMS = {
    "rune sword": make_item("Rune Sword"),
    "iron ore": make_item("Iron Ore"),
}


def fake_search_item(name: str, limit: int = 1):
    item = FAKE_ITEMS.get(name.lower())
    return [(item, 100)] if item else []


class ControlTestBase(AsyncTestCase):
    """Wires ControlCog into a real EventManager + CommandDispatcher + in-memory SQLite DB."""

    async def asyncSetUp(self):
        set_env(
            self,
            OWNER_TWITCH_USERNAME="ownerchar",
        )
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

        self.session = session_factory

        self.town1 = FakeTown("100", "town1")
        self.town2 = FakeTown("200", "town2")
        self.manager = FakeManager(self.town1, self.town2)

        self.global_ctx = GlobalContext()
        self.global_ctx.ravenfall_manager = self.manager
        self.global_ctx.command_bans = CommandBans(session_factory)
        self.event_manager = EventManager(self.global_ctx)
        self.dispatcher = CommandDispatcher()
        self.event_manager.add_dispatcher(self.dispatcher)
        await self.event_manager.add_cog(ControlCog)
        self.cog: ControlCog = self.event_manager.cogs["ControlCog"]

        self.sent_calls: list[dict] = []

        async def fake_send_ravenfall(channel, message, timeout=15, forward=True):
            self.sent_calls.append({
                "channel": channel,
                "raw": message,
                "message": json.loads(message),
                "timeout": timeout,
                "forward": forward,
            })
            return RavenfallResponse(response={"Format": "ok", "Args": []}, response_id="ok", formatted_response="ok")

        self.send_mock = mock.AsyncMock(side_effect=fake_send_ravenfall)
        self.manager.helper_source = multichat_source(characters=[
            {"user_name": "stock1", "index": 1, "channel_id": "100", "channel_name": "town1"},
            {"user_name": "stock2", "index": 3, "channel_id": "100", "channel_name": "town1"},
            {"user_name": "stock2", "index": 1, "channel_id": "200", "channel_name": "town2"},
            {"user_name": "awaystock", "index": 2, "channel_id": "200", "channel_name": "town2"},
        ])
        self.char_info_mock = self.manager.helper_source.client.get_char_info

        self.patches = [
            mock.patch.object(control, "get_async_session", session_factory),
            mock.patch.object(gameio, "get_async_session", session_factory),
            mock.patch.object(control, "send_ravenfall", self.send_mock),
            mock.patch.object(parsers.ravenpy, "search_item", fake_search_item),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        gifting.channel_item_gift_locks.pop("100", None)
        gifting.channel_item_gift_locks.pop("200", None)
        await self.engine.dispose()

    async def seed_sender(
        self,
        channel_id: str,
        username: str,
        *,
        platform_id: str = "42",
        is_broadcaster: bool = False,
        is_moderator: bool = False,
        is_game_administrator: bool = False,
        is_game_moderator: bool = False,
        is_subscriber: bool = True,
        is_vip: bool = True,
        sub_tier: int = 1,
    ):
        async with self.session() as session:
            session.add(SenderData(
                channel_platform="twitch",
                channel_platform_id=str(channel_id),
                user_id=f"uid-{username}",
                character_id=f"cid-{username}",
                username=username.lower(),
                display_name=username,
                color="#FFFFFF",
                platform="twitch",
                platform_id=platform_id,
                is_broadcaster=is_broadcaster,
                is_moderator=is_moderator,
                is_subscriber=is_subscriber,
                is_vip=is_vip,
                is_game_administrator=is_game_administrator,
                is_game_moderator=is_game_moderator,
                sub_tier=sub_tier,
                identifier="1",
            ))

    async def dispatch(
        self,
        text: str,
        *,
        user: str = "chatter1",
        user_id: str | None = None,
        roles: set[UserRole] | None = None,
        town: FakeTown | None = None,
    ) -> list[str]:
        town = town or self.town1
        replies: list[str] = []

        twitch_chat = mock.AsyncMock()
        event = TwitchMessageEvent(
            platform=EventSource.Twitch,
            data=mock.Mock(),
            text=text,
            id="msg-1",
            author_login=user,
            author_name=user,
            author_id=user_id or f"id-{user}",
            author_roles=roles if roles is not None else {UserRole.USER},
            room_name=town.channel_name,
            room_id=town.channel_id,
            bot_user_login="bot",
            bot_user_name="bot",
            bot_user_id="bot-id",
            bot_twitch=mock.Mock(),
            channel_twitch=None,
            twitch_chat=twitch_chat,
        )

        await self.event_manager.process_event(event)
        for call in twitch_chat.send_message.call_args_list:
            replies.append(call.args[1])
        return replies

    async def control_logs(self) -> list[ControlLog]:
        async with self.session() as session:
            rows = list((await session.execute(select(ControlLog).order_by(ControlLog.id.asc()))).scalars())
            session.expunge_all()
            return rows


class KillSwitchTests(ControlTestBase):
    async def test_defaults_to_off_on_deploy_and_logs_refusal(self):
        self.assertFalse(self.cog.is_enabled(self.town1.channel_id))
        self.assertFalse(self.cog.is_enabled(self.town2.channel_id))

        replies = await self.dispatch("!control stock1 !train fishing 90")
        self.assertEqual(replies, ["!control is currently disabled."])
        self.send_mock.assert_not_awaited()
        self.char_info_mock.assert_not_awaited()

        logs = await self.control_logs()
        self.assertEqual(len(logs), 1)
        self.assertFalse(logs[0].allowed)
        self.assertEqual(logs[0].refusal_reason, "!control is currently disabled.")
        self.assertEqual(logs[0].character, "stock1")
        self.assertEqual(logs[0].raw_text, "!control stock1 !train fishing 90")

    async def test_only_admins_can_toggle_kill_switch(self):
        for role in (UserRole.USER, UserRole.MODERATOR):
            for cmd in ("!control enable", "!control disable", "!control enable all", "!control disable all"):
                replies = await self.dispatch(cmd, user=f"u_{role.value}", roles={role})
                self.assertFalse(self.cog.is_enabled(self.town1.channel_id))
                if replies:
                    self.assertIn("permission", replies[0].lower())

    async def test_per_town_and_global_kill_switch_behaviour(self):
        # Enable only town1
        replies = await self.dispatch("!control enable", user="admin", roles={UserRole.ADMINISTRATOR})
        self.assertEqual(replies, ["!control is now enabled for town1."])
        self.assertTrue(self.cog.is_enabled(self.town1.channel_id))
        self.assertFalse(self.cog.is_enabled(self.town2.channel_id))

        # Works in town1, refused in town2
        await self.dispatch("!control stock1 !train fishing", user="u1", town=self.town1)
        self.assertEqual(len(self.sent_calls), 1)

        town2_replies = await self.dispatch("!control awaystock !train fishing", user="u2", town=self.town2)
        self.assertEqual(town2_replies, ["!control is currently disabled."])
        self.assertEqual(len(self.sent_calls), 1)

        # Global kill switch immediately turns off individually enabled towns too
        replies = await self.dispatch("!control disable --all", user="admin", roles={UserRole.ADMINISTRATOR})
        self.assertEqual(replies, ["!control is now disabled globally."])
        self.assertFalse(self.cog.is_enabled(self.town1.channel_id))
        self.assertFalse(self.cog.is_enabled(self.town2.channel_id))

        # Global enable turns on all towns, and per-town disable overrides one town
        replies = await self.dispatch("!control enable all", user="admin", roles={UserRole.ADMINISTRATOR})
        self.assertEqual(replies, ["!control is now enabled globally."])
        self.assertTrue(self.cog.is_enabled(self.town1.channel_id))
        self.assertTrue(self.cog.is_enabled(self.town2.channel_id))

        replies = await self.dispatch("!control off -c=town2", user="admin", roles={UserRole.ADMINISTRATOR})
        self.assertEqual(replies, ["!control is now disabled for town2."])
        self.assertTrue(self.cog.is_enabled(self.town1.channel_id))
        self.assertFalse(self.cog.is_enabled(self.town2.channel_id))

        status = await self.dispatch("!control status -c=town2", user="admin", roles={UserRole.ADMINISTRATOR})
        self.assertEqual(status, ["!control is disabled for town2 (global: enabled)."])

    async def test_switches_survive_a_restart(self):
        await self.dispatch("!control enable all", user="admin", roles={UserRole.ADMINISTRATOR})
        await self.dispatch("!control off -c=town2", user="admin", roles={UserRole.ADMINISTRATOR})

        restarted = ControlCog(self.event_manager)
        await restarted._ensure_switches_loaded()
        self.assertTrue(restarted.is_enabled(self.town1.channel_id))
        self.assertFalse(restarted.is_enabled(self.town2.channel_id))

        # A global disable also removes the saved per-town switches.
        await self.dispatch("!control enable", user="admin", roles={UserRole.ADMINISTRATOR})
        await self.dispatch("!control disable all", user="admin", roles={UserRole.ADMINISTRATOR})
        restarted = ControlCog(self.event_manager)
        await restarted._ensure_switches_loaded()
        self.assertFalse(restarted.is_enabled(self.town1.channel_id))
        self.assertFalse(restarted.is_enabled(self.town2.channel_id))

    async def test_switch_stays_off_when_the_database_cannot_be_read(self):
        await self.cog.set_town_enabled(self.town1.channel_id, True)
        restarted = ControlCog(self.event_manager)
        with mock.patch.object(control, "load_control_switches", mock.AsyncMock(side_effect=RuntimeError("db down"))):
            await restarted._ensure_switches_loaded()
        self.assertFalse(restarted.is_enabled(self.town1.channel_id))
        # It retries on the next use.
        await restarted._ensure_switches_loaded()
        self.assertTrue(restarted.is_enabled(self.town1.channel_id))


class BlacklistTests(ControlTestBase):
    ADMIN = {UserRole.ADMINISTRATOR}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.cog.set_town_enabled(self.town1.channel_id, True)

    async def test_blocked_character_is_refused_and_logged(self):
        replies = await self.dispatch("!control block @Stock1", user="admin", roles=self.ADMIN)
        self.assertEqual(replies, ["stock1 can no longer be controlled."])

        replies = await self.dispatch("!control STOCK1 !train fishing")
        self.assertEqual(replies, ["STOCK1 can't be controlled."])
        self.send_mock.assert_not_awaited()
        self.char_info_mock.assert_not_awaited()
        logs = await self.control_logs()
        self.assertFalse(logs[-1].allowed)
        self.assertEqual(logs[-1].character, "stock1")

        # Other characters are unaffected, and the blocked one can still receive gifts.
        replies = await self.dispatch("!control stock2 !gift stock1 rune sword", user="u2")
        self.assertEqual(replies, [])
        self.assertEqual(len(self.sent_calls), 1)

    async def test_unblock_and_list(self):
        await self.dispatch("!control block stock1", user="admin", roles=self.ADMIN)
        await self.dispatch("!control block stock2", user="admin", roles=self.ADMIN)
        replies = await self.dispatch("!control blocked", user="admin", roles=self.ADMIN)
        self.assertEqual(replies, ["Blocked from !control: stock1, stock2"])

        replies = await self.dispatch("!control unblock stock1", user="admin", roles=self.ADMIN)
        self.assertEqual(replies, ["stock1 can be controlled again."])
        replies = await self.dispatch("!control unblock stock1", user="admin", roles=self.ADMIN)
        self.assertEqual(replies, ["stock1 was not blocked."])

        replies = await self.dispatch("!control stock1 !train fishing")
        self.assertEqual(replies, [])
        self.assertEqual(len(self.sent_calls), 1)

    async def test_blacklist_survives_a_restart(self):
        await self.dispatch("!control block stock1", user="admin", roles=self.ADMIN)
        restarted = ControlCog(self.event_manager)
        await restarted._ensure_switches_loaded()
        self.assertTrue(restarted.is_blocked("Stock1"))
        self.assertFalse(restarted.is_blocked("stock2"))

    async def test_only_admins_can_change_the_blacklist(self):
        for role in (UserRole.USER, UserRole.MODERATOR):
            await self.dispatch("!control block stock1", user=f"u_{role.value}", roles={role})
        self.assertFalse(self.cog.is_blocked("stock1"))


class ListTests(ControlTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.cog.set_town_enabled(self.town1.channel_id, True)
        self.upload = mock.AsyncMock(return_value="https://pastes.dev/abc")
        patcher = mock.patch.object(control, "upload_to_bin", self.upload)
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_characters(self, count):
        extra = [f"alt{i:02d}" for i in range(count)]
        self.char_info_mock.return_value["data"].extend(
            {"user_name": n, "index": 2, "channel_id": "100"} for n in extra
        )
        self.town1.players.extend(extra)

    async def test_a_short_list_is_said_in_chat(self):
        replies = await self.dispatch("!control list")
        self.assertEqual(replies, ["3 controllable: ownerchar, stock1 #1, stock2 #3"])
        self.upload.assert_not_awaited()

    async def test_blocked_and_absent_characters_are_left_out(self):
        await self.dispatch("!control block stock2", user="admin", roles={UserRole.ADMINISTRATOR})
        # awaystock is the streamer's but not in town1.
        replies = await self.dispatch("!control list")
        self.assertEqual(replies, ["2 controllable: ownerchar, stock1 #1"])

    async def test_a_long_list_gets_a_paste_link(self):
        self.add_characters(10)
        replies = await self.dispatch("!control list")
        self.assertEqual(replies, [
            "13 controllable: alt00 #2, alt01 #2, alt02 #2, alt03 #2, alt04 #2 and 8 more ✦ https://pastes.dev/abc"
        ])
        pasted = self.upload.await_args.args[0].splitlines()
        self.assertIn("in town1 (13,", pasted[0])
        self.assertEqual(pasted[2:], [f"alt{i:02d} #2" for i in range(10)] + ["ownerchar", "stock1 #1", "stock2 #3"])

    async def test_a_failed_upload_still_answers(self):
        self.add_characters(10)
        self.upload.side_effect = RuntimeError("paste site down")
        replies = await self.dispatch("!control list")
        self.assertEqual(replies, ["13 controllable: alt00 #2, alt01 #2, alt02 #2, alt03 #2, alt04 #2 and 8 more"])

    async def test_says_when_control_is_off(self):
        self.town2.players = ["awaystock", "bob"]
        replies = await self.dispatch("!control list", town=self.town2)
        self.assertEqual(replies, ["1 controllable: awaystock #2 (!control is off here)"])
        replies = await self.dispatch("!controllable -c=town2")
        self.assertEqual(replies, ["1 controllable: awaystock #2 (!control is off here)"])

    async def test_says_when_no_one_can_be_controlled(self):
        self.town1.players = ["bob", "stranger"]
        replies = await self.dispatch("!control list")
        self.assertEqual(replies, ["No characters can be controlled in town1."])

    async def test_fails_closed_when_lookups_fail(self):
        self.town1.query_error = True
        replies = await self.dispatch("!control list")
        self.assertEqual(replies, ["Could not check the streamer's characters right now."])


class UserBanTests(ControlTestBase):
    ADMIN = {UserRole.ADMINISTRATOR}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.cog.set_town_enabled(self.town1.channel_id, True)
        # Twitch login lookups: troll -> id 777.
        users = {"troll": SimpleNamespace(id="777")}

        async def get_users(logins):
            for login in logins:
                if login in users:
                    yield users[login]

        self.global_ctx.bot_twitch = SimpleNamespace(get_users=get_users)

    async def test_banned_user_is_refused(self):
        replies = await self.dispatch("!control ban @Troll", user="admin", roles=self.ADMIN)
        self.assertEqual(replies, ["troll can no longer use !control."])

        replies = await self.dispatch("!control stock1 !train fishing", user="troll", user_id="777")
        self.assertEqual(replies, ["You can't use !control."])
        self.send_mock.assert_not_awaited()
        self.char_info_mock.assert_not_awaited()

        # Others can still use it.
        replies = await self.dispatch("!control stock1 !train fishing", user="friend")
        self.assertEqual(replies, [])
        self.assertEqual(len(self.sent_calls), 1)

    async def test_a_renamed_user_is_still_banned_by_id(self):
        await self.dispatch("!control ban troll", user="admin", roles=self.ADMIN)
        replies = await self.dispatch("!control stock1 !train fishing", user="newname", user_id="777")
        self.assertEqual(replies, ["You can't use !control."])

    async def test_a_user_twitch_cannot_find_is_banned_by_login(self):
        replies = await self.dispatch("!control ban ghost", user="admin", roles=self.ADMIN)
        self.assertEqual(replies, ["ghost can no longer use !control."])
        replies = await self.dispatch("!control stock1 !train fishing", user="ghost")
        self.assertEqual(replies, ["You can't use !control."])

    async def test_unban_list_and_restart(self):
        await self.dispatch("!control ban troll", user="admin", roles=self.ADMIN)
        await self.dispatch("!control ban ghost", user="admin", roles=self.ADMIN)
        replies = await self.dispatch("!control banned", user="admin", roles=self.ADMIN)
        self.assertEqual(replies, ["Banned from !control: ghost, troll"])

        restarted = CommandBans(self.session)
        await restarted.load()
        self.assertTrue(restarted.is_banned("someone", "777", "control"))
        self.assertTrue(restarted.is_banned("ghost", None, "control"))

        replies = await self.dispatch("!control unban troll", user="admin", roles=self.ADMIN)
        self.assertEqual(replies, ["troll can use !control again."])
        replies = await self.dispatch("!control unban troll", user="admin", roles=self.ADMIN)
        self.assertEqual(replies, ["troll was not banned from !control."])
        self.assertFalse(self.global_ctx.command_bans.is_banned("troll", "777", "control"))

    async def test_unban_says_when_every_command_is_banned(self):
        await self.global_ctx.command_bans.ban("troll", "777", ["*"])
        replies = await self.dispatch("!control unban troll", user="admin", roles=self.ADMIN)
        self.assertEqual(replies, ["troll is banned from every command. !cmdunban lifts that."])

    async def test_only_admins_can_ban(self):
        for role in (UserRole.USER, UserRole.MODERATOR):
            await self.dispatch("!control ban troll", user=f"u_{role.value}", roles={role})
        self.assertFalse(self.global_ctx.command_bans.is_banned("troll", "777", "control"))

    async def test_bad_username_is_refused(self):
        replies = await self.dispatch("!control ban not-a-name!", user="admin", roles=self.ADMIN)
        self.assertEqual(replies, ["'not-a-name!' is not a Twitch username."])


class TargetValidationAndTranslationTests(ControlTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.cog.set_town_enabled(self.town1.channel_id, True)

    async def test_refuses_non_owner_character(self):
        replies = await self.dispatch("!control stranger !train fishing")
        self.assertEqual(replies, ["stranger is not one of the streamer's characters."])
        self.send_mock.assert_not_awaited()

        logs = await self.control_logs()
        self.assertEqual(len(logs), 1)
        self.assertFalse(logs[0].allowed)
        self.assertEqual(logs[0].character, "stranger")
        self.assertIn("not one of the streamer's characters", logs[0].refusal_reason)

    async def test_refuses_owner_character_not_in_town(self):
        replies = await self.dispatch("!control awaystock !train fishing")
        self.assertEqual(replies, ["awaystock is not in town1."])
        self.send_mock.assert_not_awaited()

        logs = await self.control_logs()
        self.assertEqual(len(logs), 1)
        self.assertFalse(logs[0].allowed)
        self.assertEqual(logs[0].character, "awaystock")
        self.assertEqual(logs[0].refusal_reason, "awaystock is not in town1.")

    async def test_fails_closed_when_multichat_or_town_query_fails(self):
        self.char_info_mock.return_value = {"status": 500, "error": "down"}
        replies = await self.dispatch("!control stock1 !train fishing", user="u1")
        self.assertEqual(replies, ["Could not verify the streamer's characters right now."])
        self.send_mock.assert_not_awaited()

        self.char_info_mock.return_value = {"status": 200, "data": [{"user_name": "stock1"}]}
        self.town1.query_error = True
        replies = await self.dispatch("!control stock1 !train fishing", user="u2")
        self.assertEqual(replies, ["Could not check who is in this town right now."])
        self.send_mock.assert_not_awaited()

    async def test_refuses_disallowed_game_command_and_logs_reason(self):
        replies = await self.dispatch("!control stock1 !kick bob")
        self.assertEqual(replies, ["!kick is not allowed"])
        self.send_mock.assert_not_awaited()

        logs = await self.control_logs()
        self.assertEqual(len(logs), 1)
        self.assertFalse(logs[0].allowed)
        self.assertIsNone(logs[0].identifier)
        self.assertIsNone(logs[0].content)
        self.assertEqual(logs[0].refusal_reason, "!kick is not allowed")

    async def test_the_streamer_and_admins_get_the_same_refusals(self):
        # No role gets around the allowlist: !control is limited for everyone.
        for user, role in (("abrokecube", UserRole.BOT_ADMINISTRATOR), ("admin", UserRole.ADMINISTRATOR)):
            with self.subTest(role=role):
                replies = await self.dispatch("!control stock1 !kick bob", user=user, roles={role})
                self.assertEqual(replies, ["!kick is not allowed"])
                replies = await self.dispatch("!control stock1 !gift bob rune sword", user=f"{user}2", roles={role})
                self.assertEqual(len(replies), 1)
        self.send_mock.assert_not_awaited()

    async def test_refuses_gift_to_non_owner(self):
        replies = await self.dispatch("!control stock1 !gift stranger 5 rune sword")
        self.assertEqual(replies, ["Only the streamer's own characters can be given things"])
        self.send_mock.assert_not_awaited()


class SafeSenderAndRoutingTests(ControlTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.cog.set_town_enabled(self.town1.channel_id, True)

    async def test_uses_safe_sender_with_elevated_flags_cleared_and_logs_success(self):
        await self.seed_sender(
            self.town1.channel_id,
            "ownerchar",
            platform_id="777",
            is_broadcaster=True,
            is_moderator=True,
            is_game_administrator=True,
            is_game_moderator=True,
            is_subscriber=True,
            is_vip=True,
            sub_tier=3,
        )

        replies = await self.dispatch("!control @OwnerChar !train fishing 90", user="viewer1")
        # Replies come from RavenBot via send_ravenfall(forward=True), no duplicate bot reply
        self.assertEqual(replies, [])
        self.assertEqual(len(self.sent_calls), 1)

        call = self.sent_calls[0]
        self.assertTrue(call["forward"])
        msg = call["message"]
        self.assertEqual(msg["Identifier"], "task")
        self.assertEqual(json.loads(msg["Content"]), {"Task": "Fishing", "Arguments": ["fishing", "90"]})

        sender = msg["Sender"]
        self.assertEqual(sender["Username"], "ownerchar")
        self.assertEqual(sender["PlatformId"], "777")
        self.assertFalse(sender["IsBroadcaster"])
        self.assertFalse(sender["IsModerator"])
        self.assertFalse(sender["IsGameAdministrator"])
        self.assertFalse(sender["IsGameModerator"])
        self.assertTrue(sender["IsSubscriber"])
        self.assertTrue(sender["IsVip"])
        self.assertEqual(sender["SubTier"], 3)

        logs = await self.control_logs()
        self.assertEqual(len(logs), 1)
        row = logs[0]
        self.assertTrue(row.allowed)
        self.assertEqual(row.channel_id, "100")
        self.assertEqual(row.channel_name, "town1")
        self.assertEqual(row.user_login, "viewer1")
        self.assertEqual(row.character, "ownerchar")
        self.assertEqual(row.raw_text, "!control @OwnerChar !train fishing 90")
        self.assertEqual(row.identifier, "task")
        self.assertEqual(json.loads(row.content), {"Task": "Fishing", "Arguments": ["fishing", "90"]})
        self.assertEqual(row.sender_name, "ownerchar")
        self.assertIsNone(row.refusal_reason)
        self.assertIsNotNone(row.timestamp)

        # Verify query helper returns newest first
        async with self.session() as session:
            recent = await get_recent_control_logs(session, channel_id="100", user_login="VIEWER1")
            recent_ids = [r.id for r in recent]
        self.assertEqual(recent_ids, [row.id])

    async def test_inspect_with_target_uses_target_as_safe_sender(self):
        await self.seed_sender(self.town1.channel_id, "stock1", platform_id="101")
        await self.seed_sender(
            self.town1.channel_id,
            "bob",
            platform_id="202",
            is_broadcaster=True,
            is_moderator=True,
            is_game_administrator=True,
            is_game_moderator=True,
        )

        replies = await self.dispatch("!control stock1 !inspect @bob", user="viewer1")
        self.assertEqual(replies, [])
        self.assertEqual(len(self.sent_calls), 1)

        msg = self.sent_calls[0]["message"]
        self.assertEqual(msg["Identifier"], "inspect")
        self.assertEqual(json.loads(msg["Content"]), {})
        sender = msg["Sender"]
        self.assertEqual(sender["Username"], "bob")
        self.assertEqual(sender["PlatformId"], "202")
        self.assertFalse(sender["IsBroadcaster"])
        self.assertFalse(sender["IsModerator"])
        self.assertFalse(sender["IsGameAdministrator"])
        self.assertFalse(sender["IsGameModerator"])

        logs = await self.control_logs()
        self.assertEqual(len(logs), 1)
        self.assertTrue(logs[0].allowed)
        self.assertEqual(logs[0].character, "stock1")
        self.assertEqual(logs[0].sender_name, "bob")

    async def test_bare_inspect_uses_controlled_character_as_sender(self):
        await self.seed_sender(self.town1.channel_id, "stock1", platform_id="101")
        await self.dispatch("!control stock1 !inspect", user="viewer1")
        self.assertEqual(len(self.sent_calls), 1)
        self.assertEqual(self.sent_calls[0]["message"]["Sender"]["Username"], "stock1")

    async def test_inspect_still_refuses_non_owner_controlled_character(self):
        replies = await self.dispatch("!control stranger !inspect bob", user="viewer1")
        self.assertEqual(replies, ["stranger is not one of the streamer's characters."])
        self.send_mock.assert_not_awaited()

    async def test_inspect_unseen_target_builds_safe_minimal_sender(self):
        replies = await self.dispatch("!control stock1 !inspect unseen", user="viewer1")
        self.assertEqual(replies, [])
        self.assertEqual(len(self.sent_calls), 1)
        sender = self.sent_calls[0]["message"]["Sender"]
        self.assertEqual(sender["Username"], "unseen")
        self.assertIsNone(sender["PlatformId"])
        self.assertFalse(sender["IsBroadcaster"])
        self.assertFalse(sender["IsModerator"])
        self.assertFalse(sender["IsGameAdministrator"])
        self.assertFalse(sender["IsGameModerator"])

    async def test_duel_uses_sender_data_lookup_and_falls_back_to_minimal_user(self):
        await self.seed_sender(
            self.town1.channel_id,
            "bob",
            platform_id="555",
            is_broadcaster=True,
            is_moderator=True,
        )
        await self.dispatch("!control stock1 !duel bob", user="u1")
        duel_target = json.loads(self.sent_calls[0]["message"]["Content"])
        self.assertEqual(duel_target["Username"], "bob")
        self.assertEqual(duel_target["PlatformId"], "555")
        self.assertFalse(duel_target["IsBroadcaster"])
        self.assertFalse(duel_target["IsModerator"])

        await self.dispatch("!control stock1 !duel unseen", user="u2")
        unseen_target = json.loads(self.sent_calls[1]["message"]["Content"])
        self.assertEqual(unseen_target, minimal_user("unseen"))

    async def test_a_kick_town_gets_no_twitch_ids_from_before_it_moved(self):
        self.town1.on_twitch = False
        await self.seed_sender(self.town1.channel_id, "bob", platform_id="555")
        await self.dispatch("!control stock1 !duel bob", user="u1")
        self.assertEqual(json.loads(self.sent_calls[0]["message"]["Content"]), minimal_user("bob"))

    async def test_silent_command_timeout_is_treated_as_success(self):
        self.send_mock.side_effect = GameTimeoutError("Timed out")
        replies = await self.dispatch("!control stock1 !show", user="u1")
        self.assertEqual(replies, [])
        logs = await self.control_logs()
        self.assertEqual(len(logs), 1)
        self.assertTrue(logs[0].allowed)
        self.assertEqual(logs[0].identifier, "observe")

    async def test_non_silent_game_errors_reply_and_log_failure(self):
        self.send_mock.side_effect = GameTimeoutError("Timed out waiting for response")
        replies = await self.dispatch("!control stock1 !train fishing", user="u1")
        self.assertEqual(replies, ["Ravenfall did not respond in time."])

        self.send_mock.side_effect = CouldNotSendMessageError("middleman down")
        replies2 = await self.dispatch("!control stock1 !train fishing", user="u2")
        self.assertEqual(replies2, ["Could not reach Ravenfall right now."])

        logs = await self.control_logs()
        self.assertEqual(len(logs), 2)
        self.assertFalse(logs[0].allowed)
        self.assertEqual(logs[0].identifier, "task")
        self.assertIn("Timed out", logs[0].refusal_reason)
        self.assertFalse(logs[1].allowed)
        self.assertIn("middleman down", logs[1].refusal_reason)


class LockingTests(ControlTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.cog.set_town_enabled(self.town1.channel_id, True)

    async def test_there_is_no_cooldown(self):
        for skill in ("fishing", "mining", "cooking"):
            self.assertEqual(await self.dispatch(f"!control stock1 !train {skill}", user="alice"), [])
        self.assertEqual(await self.dispatch("!control stock1 !kick bob", user="alice"), ["!kick is not allowed"])
        self.assertEqual(await self.dispatch("!control stock1 !train farming", user="alice"), [])
        self.assertEqual(len(self.sent_calls), 4)

    async def test_per_character_lock_serializes_same_character_and_allows_parallel_characters(self):
        events: list[str] = []
        first_started = asyncio.Event()
        release_first = asyncio.Event()

        async def slow_send(channel, message, timeout=15, forward=True):
            parsed = json.loads(message)
            who = parsed["Sender"]["Username"]
            task = json.loads(parsed["Content"])["Task"]
            events.append(f"start:{who}:{task}")
            if who == "stock1" and task == "Fishing":
                first_started.set()
                await release_first.wait()
            events.append(f"end:{who}:{task}")
            return RavenfallResponse(response={"Format": "ok", "Args": []}, response_id="ok", formatted_response="ok")

        self.send_mock.side_effect = slow_send

        t1 = asyncio.create_task(self.dispatch("!control stock1 !train fishing", user="u1"))
        await first_started.wait()

        # Concurrent command on the SAME character must wait for t1 to finish
        t2 = asyncio.create_task(self.dispatch("!control stock1 !train mining", user="u2"))
        # Concurrent command on a DIFFERENT character runs immediately
        t3 = asyncio.create_task(self.dispatch("!control stock2 !train cooking", user="u3"))

        await t3
        self.assertIn("end:stock2:Cooking", events)
        self.assertNotIn("start:stock1:Mining", events)

        release_first.set()
        await asyncio.gather(t1, t2)

        self.assertLess(events.index("end:stock1:Fishing"), events.index("start:stock1:Mining"))

    async def test_gift_command_acquires_town_gift_lock(self):
        lock = gifting.gift_lock(self.town1)
        await lock.acquire()
        try:
            task = asyncio.create_task(
                self.dispatch("!control stock1 !gift stock2 5 rune sword", user="u1")
            )
            # Give the task time to reach the gift_lock
            await asyncio.sleep(0.05)
            self.assertFalse(task.done())
            self.assertEqual(len(self.sent_calls), 0)
        finally:
            lock.release()

        await task
        self.assertEqual(len(self.sent_calls), 1)
        self.assertEqual(self.sent_calls[0]["message"]["Identifier"], "gift_item")
        self.assertEqual(json.loads(self.sent_calls[0]["message"]["Content"]), "stock2 Rune Sword 5")

    async def test_send_command_acquires_town_gift_lock(self):
        lock = gifting.gift_lock(self.town1)
        await lock.acquire()
        try:
            task = asyncio.create_task(
                self.dispatch("!control stock1 !send 2 5 rune sword", user="u1")
            )
            await asyncio.sleep(0.05)
            self.assertFalse(task.done())
            self.assertEqual(len(self.sent_calls), 0)
        finally:
            lock.release()

        await task
        self.assertEqual(len(self.sent_calls), 1)
        self.assertEqual(self.sent_calls[0]["message"]["Identifier"], "send_item")
        self.assertEqual(json.loads(self.sent_calls[0]["message"]["Content"]), "2 Rune Sword 5")


class ControlModuleImportTests(unittest.TestCase):
    def test_importing_control_cog_does_not_read_settings(self):
        code = (
            "import bot.config, bot.cogs.control\n"
            "assert bot.config.get_settings.cache_info().currsize == 0, 'settings were read at import'\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
