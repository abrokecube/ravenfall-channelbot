"""Run with: python -m unittest tests.test_helper_smalltalk

The uptime change (both prefixes, Ravenfall and bot), `ping` on `?`, and the
helper's small-talk commands and `rf_reauth`.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from bot.cogs.helper import smalltalk as smalltalk_module
from bot.cogs.helper.smalltalk import SmallTalkCog
from bot.cogs.info import InfoCog
from bot.cogs.testing import TestingCog
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import Dispatcher, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import TwitchMessageEvent
from bot.commands.global_context import GlobalContext
from tests.async_case import AsyncTestCase
from tests.test_channel_bugfixes import set_env

SENT: list[tuple[str, dict]] = []


class RecordingMessage(TwitchMessageEvent):
    async def send(self, text, **kwargs):
        SENT.append((text, kwargs))

    async def reply(self, text, **kwargs):
        SENT.append((text, kwargs))


def make_message(text: str, user: str = "viewer", room: str = "town1") -> TwitchMessageEvent:
    return RecordingMessage(
        data=mock.Mock(),
        text=text,
        id="msg-1",
        author_login=user,
        author_name=user,
        author_id=f"id-{user}",
        author_roles={UserRole.USER},
        room_name=room,
        room_id=f"room-{room}",
        bot_user_login="bot",
        bot_user_name="bot",
        bot_user_id="bot",
        bot_twitch=mock.Mock(),
        channel_twitch=None,
        twitch_chat=mock.AsyncMock(),
    )


class CogTestCase(AsyncTestCase):
    async def asyncSetUp(self):
        SENT.clear()
        self.global_ctx = GlobalContext()
        self.event_manager = EventManager(self.global_ctx)
        self.bot_dispatcher = CommandDispatcher(prefix="!", dispatcher_id=Dispatcher.Command)
        self.helper_dispatcher = CommandDispatcher(
            prefix="?", dispatcher_id=Dispatcher.HelperCommand
        )
        self.event_manager.add_dispatcher(self.bot_dispatcher)
        self.event_manager.add_dispatcher(self.helper_dispatcher)

    async def run_command(self, text: str, user: str = "viewer"):
        await self.event_manager.process_event(make_message(text, user=user))


class Uptime(CogTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.town = SimpleNamespace(
            channel_name="town1",
            channel_id="room-town1",
            get_query=mock.AsyncMock(return_value={"secondssincestart": 3 * 3600 + 12 * 60}),
        )
        self.global_ctx.ravenfall_manager = SimpleNamespace(
            get_channel=lambda *, channel_id=None, channel_name=None: self.town
            if channel_name in ("town1", None) or channel_id == "room-town1"
            else None
        )
        self.global_ctx.started_at = datetime.now() - timedelta(days=2, hours=4, minutes=5)
        await self.event_manager.add_cog(InfoCog)

    async def test_both_prefixes_give_ravenfall_and_bot_uptime_in_one_reply(self):
        for prefix in ("!", "?"):
            SENT.clear()
            await self.run_command(f"{prefix}uptime")
            self.assertEqual(len(SENT), 1, f"{prefix}uptime should be one reply")
            text = SENT[0][0]
            self.assertEqual(text, "Ravenfall uptime: 3h 12m • Bot uptime: 2d 4h")

    async def test_offline_game_still_gives_bot_uptime(self):
        self.town.get_query.return_value = None
        for prefix in ("!", "?"):
            SENT.clear()
            await self.run_command(f"{prefix}uptime")
            self.assertEqual(len(SENT), 1)
            text = SENT[0][0]
            self.assertIn("Ravenfall is offline", text)
            self.assertIn("Bot uptime: 2d 4h", text)

    async def test_a_context_without_started_at_falls_back_to_now(self):
        del self.global_ctx.started_at
        await self.run_command("!uptime")
        self.assertIn("Bot uptime:", SENT[0][0])


class Ping(CogTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.event_manager.add_cog(TestingCog)

    async def test_ping_answers_on_both_prefixes(self):
        for prefix in ("!", "?"):
            SENT.clear()
            await self.run_command(f"{prefix}ping")
            self.assertEqual(SENT, [("Pong!", {})])

    async def test_execute_text_still_finds_ping(self):
        result = await self.event_manager.execute_text(
            "ping", make_message("?ping"), capture_responses=True
        )
        self.assertIsNone(result.error)
        self.assertEqual([r.text for r in result.responses], ["Pong!"])


class SmallTalk(CogTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.event_manager.add_cog(SmallTalkCog)

    async def test_greetings_are_on_the_helper_prefix_only(self):
        self.assertIn("hello", self.helper_dispatcher.listeners)
        self.assertNotIn("hello", self.bot_dispatcher.listeners)

        SENT.clear()
        await self.run_command("!hello")
        self.assertEqual(SENT, [])

        await self.run_command("?hello")
        self.assertEqual(SENT, [("hiii viewer!", {})])

    async def test_aliases_and_a_named_user(self):
        await self.run_command("?hi someone")
        self.assertEqual(SENT, [("hiii someone!", {})])
        SENT.clear()
        await self.run_command("?bye someone")
        self.assertEqual(SENT, [("byeee someone", {})])

    async def test_goodbye_defaults_to_the_caller(self):
        await self.run_command("?goodbye")
        self.assertEqual(SENT, [("byeee viewer", {})])


class RfReauth(CogTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ravennest = SimpleNamespace(_authenticate=mock.AsyncMock(return_value=True))
        self.global_ctx.ravennest = self.ravennest

    async def test_only_the_owner_may_use_it(self):
        set_env(self, OWNER_TWITCH_ID="id-someone-else")
        await self.event_manager.add_cog(SmallTalkCog)
        await self.run_command("?rf_reauth", user="viewer")
        self.assertIn("❌", SENT[0][0])
        self.ravennest._authenticate.assert_not_awaited()

    async def test_the_owner_reauthenticates(self):
        set_env(self, OWNER_TWITCH_ID="id-viewer")
        await self.event_manager.add_cog(SmallTalkCog)
        await self.run_command("?rf_reauth")
        self.ravennest._authenticate.assert_awaited_once()
        self.assertEqual(SENT, [("Successful", {})])

    async def test_a_failed_reauthentication_says_unsuccessful(self):
        set_env(self, OWNER_TWITCH_ID="id-viewer")
        self.ravennest._authenticate.return_value = False
        await self.event_manager.add_cog(SmallTalkCog)
        await self.run_command("?rf_reauth")
        self.assertEqual(SENT, [("Unsuccessful", {})])

    async def test_a_missing_client_and_an_error_reply(self):
        set_env(self, OWNER_TWITCH_ID="id-viewer")
        self.global_ctx.ravennest = None
        await self.event_manager.add_cog(SmallTalkCog)
        await self.run_command("?rf_reauth")
        self.assertEqual(SENT, [("❌ The RavenNest client isn't set up.", {})])

    async def test_an_exception_is_reported(self):
        set_env(self, OWNER_TWITCH_ID="id-viewer")
        self.ravennest._authenticate.side_effect = RuntimeError("boom")
        await self.event_manager.add_cog(SmallTalkCog)
        await self.run_command("?rf_reauth")
        self.assertEqual(SENT, [("❌ Re-authentication failed: boom", {})])
