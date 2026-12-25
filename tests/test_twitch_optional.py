"""The bot without a working Twitch login (bot/twitchconnection.py, RFChannel.has_chat).

Run with: python -m unittest tests.test_twitch_optional
"""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest import mock

from twitchAPI.type import ChatEvent, InvalidRefreshTokenException

from bot import ravenfallchannel, twitchconnection, viewerlookup
from bot.commands.bans import lookup_twitch_id
from bot.commands.event_manager import EventManager
from bot.commands.global_context import GlobalContext
from bot.config import ChannelConfig, Settings
from bot.messageprocessor import MessageMetadata
from bot.ravenfallmanager import RFChannelManager
from bot.twitchconnection import TwitchConnection, TwitchUnavailable, describe
from tests.async_case import AsyncTestCase
from tests.fake_chat import ready_chat
from tests.test_channel_bugfixes import make_town, set_env

SECRET = "app-secret"
TO_GAME = MessageMetadata(source="client", connection_id="rf_town", is_api=False, client_addr="", server_addr="")


def channel(name: str, channel_id: str, **kwargs) -> ChannelConfig:
    return ChannelConfig.from_dict({
        "channel_id": channel_id, "channel_name": name, "rf_query_url": "http://localhost:1",
        "sandboxie_box": name, "ravenfall_start_script": "", "middleman_connection_id": name, **kwargs,
    })


class FakeTwitch:
    """Twitch(), awaited, with one account per access token: `token-<user id>`."""

    made: list[FakeTwitch] = []
    refused: set[str] = set()
    hanging: set[str] = set()
    unknown: set[str] = set()

    def __init__(self, app_id, app_secret, target_app_auth_scope=None):
        self.user_id = None
        self.closed = False
        self.update_redemption_status = mock.AsyncMock()
        FakeTwitch.made.append(self)

    def __await__(self):
        async def ready():
            return self
        return ready().__await__()

    async def set_user_authentication(self, token, scopes, refresh_token):
        if token in self.hanging:
            await asyncio.Event().wait()
        if token in self.refused:
            raise InvalidRefreshTokenException("Invalid refresh token")
        self.user_id = token.removeprefix("token-")

    async def get_users(self, **_kwargs):
        if self.user_id not in self.unknown:
            yield SimpleNamespace(id=self.user_id, login=f"user{self.user_id}", display_name=f"User{self.user_id}")

    async def close(self):
        self.closed = True


class FakeChat:
    made: list[FakeChat] = []
    mode = "works"  # or "start hangs", "start fails", "never ready", "create fails"

    def __init__(self, twitch, initial_channel):
        self.twitch = twitch
        self._join_target = initial_channel
        self.handlers: dict = {}
        self.is_ready = False
        self.stopped = threading.Event()
        self.start_thread_daemon = None
        FakeChat.made.append(self)

    def __await__(self):
        async def ready():
            if self.mode == "create fails":
                raise AttributeError("'NoneType' object has no attribute 'login'")
            return self
        return ready().__await__()

    def register_event(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def start(self):
        self.start_thread_daemon = threading.current_thread().daemon
        if self.mode == "start fails":
            raise RuntimeError("Chat socket thread died during startup")
        if self.mode == "start hangs":
            self.stopped.wait(10)
        elif self.mode == "works":
            self.is_ready = True

    def stop(self):
        self.is_ready = False
        self.stopped.set()

    def is_connected(self):
        return self.is_ready

    def is_in_room(self, name):
        return self.is_ready and name in self._join_target


class FakeEventSub:
    made: list[FakeEventSub] = []

    def __init__(self, twitch):
        self.twitch = twitch
        self.stopped = False
        self.callback = None
        FakeEventSub.made.append(self)

    def start(self):
        pass

    async def listen_channel_points_custom_reward_redemption_add(self, channel_id, callback):
        self.channel_id = channel_id
        self.callback = callback

    async def stop(self):
        self.stopped = True


class FakeAuthenticator:
    """A login page nobody opens, until a test sets `tokens`."""

    made: list[FakeAuthenticator] = []

    def __init__(self, twitch, scopes, force_verify):
        self.port = 17563
        self.stopped = False
        self.tokens: asyncio.Future = asyncio.get_running_loop().create_future()
        FakeAuthenticator.made.append(self)

    async def authenticate(self, use_browser, auth_url_callback):
        await auth_url_callback("https://id.twitch.tv/login-page")
        return await self.tokens

    def stop(self):
        self.stopped = True


async def until(check, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("it never happened")
        await asyncio.sleep(0.005)


class ConnectionCase(AsyncTestCase):
    def setUp(self):
        set_env(self, MULTICHAT_URL="http://multichat", RF_MIDDLEMAN_URL="http://middleman")
        for fake in (FakeTwitch, FakeChat, FakeEventSub, FakeAuthenticator):
            fake.made = []
        FakeTwitch.refused, FakeTwitch.hanging, FakeTwitch.unknown = set(), set(), set()
        FakeChat.mode = "works"
        self.tokens = {"99": "token-99", "1": "token-1", "2": "token-2"}
        self.saved: list[tuple] = []

        async def get_tokens(_session, user_id):
            token = self.tokens.get(str(user_id))
            return (token, "refresh") if token else (None, None)

        async def update_tokens(_session, user_id, access_token, _refresh_token, _name):
            self.saved.append((user_id, access_token))

        for name, value in {
            "Twitch": FakeTwitch, "Chat": FakeChat, "EventSubWebsocket": FakeEventSub,
            "UserAuthenticator": FakeAuthenticator, "get_async_session": mock.MagicMock(),
            "REQUEST_TIMEOUT": 0.2, "CHAT_READY_TIMEOUT": 0.2, "WATCH_INTERVAL": 0.01,
        }.items():
            self.enterContext(mock.patch.object(twitchconnection, name, value))
        self.enterContext(mock.patch.object(twitchconnection.db_utils, "get_tokens", get_tokens))
        self.enterContext(mock.patch.object(twitchconnection.db_utils, "update_tokens", update_tokens))

        self.channels = [
            channel("one", "1", channel_points_redeems=True),
            channel("two", "2", channel_points_redeems=True),
            channel("kicker", "3", channel_points_redeems=True, platforms=["kick"]),
        ]

    async def asyncSetUp(self):
        self.ctx = GlobalContext()
        self.events = EventManager(self.ctx)
        self.manager = SimpleNamespace(
            chat=None, twitches=self.ctx.channel_twitches, event_twitch_message=mock.AsyncMock(),
        )

    def connection(self, **settings) -> TwitchConnection:
        values = {"twitch_app_id": "app", "twitch_app_secret": SECRET, "bot_user_id": "99", "owner_twitch_id": "7"}
        connection = TwitchConnection(
            self.ctx, self.events, self.manager, self.channels, Settings(**{**values, **settings}),
        )
        self.addAsyncCleanup(connection.stop)
        return connection

    def assert_disconnected(self):
        self.assertIsNone(self.ctx.bot_twitch)
        self.assertIsNone(self.ctx.twitch_chat)
        self.assertIsNone(self.manager.chat)
        self.assertEqual(self.ctx.channel_twitches, {})
        self.assertEqual(self.events.event_sources, [])


class Connecting(ConnectionCase):
    async def test_switched_off_touches_nothing(self):
        connection = self.connection(twitch_enabled=False)
        connection.start()
        await asyncio.sleep(0.05)
        self.assertEqual((FakeTwitch.made, FakeChat.made), ([], []))
        self.assert_disconnected()
        await connection.stop()

    async def test_stop_without_start(self):
        await self.connection().stop()

    async def test_normal_start(self):
        connection = self.connection()
        connection.start()
        await until(lambda: len([e for e in FakeEventSub.made if e.callback]) == 2)
        chat = FakeChat.made[0]
        self.assertIs(self.ctx.twitch_chat, chat)
        self.assertIs(self.manager.chat, chat)
        self.assertEqual(self.ctx.bot_twitch.user_id, "99")
        self.assertEqual(chat._join_target, ["one", "two"])  # not the Kick town
        self.assertTrue(chat.start_thread_daemon)
        self.assertEqual({k: t.user_id for k, t in self.ctx.channel_twitches.items()}, {"1": "1", "2": "2"})
        self.assertEqual({e.channel_id for e in FakeEventSub.made}, {"1", "2"})
        self.assertEqual(FakeAuthenticator.made, [])
        source, = self.events.event_sources
        self.assertEqual((source.bot_user.id, source.bot_admin_uids), ("99", {"99", "7"}))

        # A message reaches the commands and the towns, once
        source.on_message = mock.AsyncMock()
        handler, = chat.handlers[ChatEvent.MESSAGE]
        await handler("hello")
        source.on_message.assert_awaited_once_with("hello")
        self.manager.event_twitch_message.assert_awaited_once_with("hello")
        # And a redeem the commands
        source.on_channel_point_redemption = mock.AsyncMock()
        await FakeEventSub.made[0].callback(SimpleNamespace(event="redeem"))
        source.on_channel_point_redemption.assert_awaited_once_with("redeem")

        await connection.stop()
        self.assert_disconnected()
        self.assertTrue(chat.stopped.is_set())
        self.assertTrue(all(t.closed for t in FakeTwitch.made))
        self.assertTrue(all(e.stopped for e in FakeEventSub.made))

    async def test_refused_login_waits_for_a_person(self):
        FakeTwitch.refused = {"token-99"}
        connection = self.connection()
        with self.assertLogs("bot.twitchconnection", "WARNING") as logs:
            connection.start()
            await until(lambda: FakeAuthenticator.made)
            await asyncio.sleep(0.5)  # well past every timeout: it keeps waiting, quietly
        self.assertEqual(len(FakeAuthenticator.made), 1)
        self.assertEqual(len(logs.output), 2)
        self.assertIn("https://id.twitch.tv/login-page", logs.output[1])
        self.assertIn("TWITCH_ENABLED=0", logs.output[1])
        self.assertNotIn("token-99", "".join(logs.output))
        self.assert_disconnected()

        FakeAuthenticator.made[0].tokens.set_result(("token-99-new", "refresh"))
        with mock.patch.object(FakeTwitch, "set_user_authentication", self.log_in_as_bot):
            await until(lambda: self.manager.chat)
        self.assertEqual(self.saved, [("99", "token-99-new")])

    @staticmethod
    async def log_in_as_bot(twitch, token, scopes, refresh_token):
        twitch.user_id = token.removeprefix("token-").removesuffix("-new")

    async def test_login_to_another_account_is_asked_again(self):
        self.tokens = {}
        self.connection().start()
        await until(lambda: FakeAuthenticator.made)
        FakeAuthenticator.made[0].tokens.set_result(("token-55", "refresh"))
        await until(lambda: len(FakeAuthenticator.made) == 2)
        self.assertTrue(FakeAuthenticator.made[0].stopped)
        self.assertEqual(self.saved, [])
        self.assert_disconnected()

    async def test_stop_while_waiting_for_a_login(self):
        self.tokens = {}
        connection = self.connection()
        connection.start()
        await until(lambda: FakeAuthenticator.made)
        await asyncio.wait_for(connection.stop(), 2)
        self.assertTrue(FakeAuthenticator.made[0].stopped)
        self.assertTrue(FakeAuthenticator.made[0].tokens.cancelled())

    async def fails_then_recovers(self, reason: str, recover):
        self.enterContext(mock.patch.object(twitchconnection, "RETRY_FIRST", 0.05))
        with self.assertLogs("bot.twitchconnection", "WARNING") as logs:
            self.connection().start()
            await until(lambda: any(reason in line for line in logs.output))
            self.assertIsNone(self.manager.chat)
            self.assertIsNone(self.ctx.bot_twitch)
            self.assertEqual(FakeAuthenticator.made, [])
            recover()
            await until(lambda: self.manager.chat)
        self.assertIn("TWITCH_ENABLED=0", logs.output[-1])

    async def test_hanging_login_is_tried_again(self):
        FakeTwitch.hanging = {"token-99"}
        await self.fails_then_recovers("took too long", FakeTwitch.hanging.clear)

    async def test_account_twitch_does_not_return(self):
        FakeTwitch.unknown = {"99"}
        await self.fails_then_recovers("it may be banned", FakeTwitch.unknown.clear)

    def chat_works(self):
        FakeChat.mode = "works"

    async def test_chat_that_cannot_be_made(self):
        FakeChat.mode = "create fails"
        await self.fails_then_recovers("AttributeError", self.chat_works)

    async def test_chat_that_fails_to_start(self):
        FakeChat.mode = "start fails"
        await self.fails_then_recovers("socket thread died", self.chat_works)

    async def test_chat_that_never_starts(self):
        """`Chat.start()` blocks, forever if it never connects: the loop must stay free."""
        FakeChat.mode = "start hangs"
        ticks = 0

        async def tick():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        ticker = asyncio.create_task(tick())
        await self.fails_then_recovers("took too long", self.chat_works)
        ticker.cancel()
        self.assertGreater(ticks, 10)
        self.assertTrue(FakeChat.made[0].stopped.is_set())

    async def test_chat_that_refuses_the_login(self):
        FakeChat.mode = "never ready"
        await self.fails_then_recovers("didn't accept the bot's login", self.chat_works)

    async def test_chat_that_goes_down_is_replaced(self):
        self.enterContext(mock.patch.object(twitchconnection, "RETRY_FIRST", 0.02))
        self.enterContext(mock.patch.object(twitchconnection, "CHAT_DOWN_LIMIT", 0.1))
        self.connection().start()
        await until(lambda: self.manager.chat)
        first = FakeChat.made[0]
        first.is_ready = False
        await until(lambda: self.manager.chat not in (None, first))
        self.assertTrue(first.stopped.is_set())
        self.assertEqual(len(self.events.event_sources), 1)

    async def test_one_channels_redeem_login_failing_leaves_the_others(self):
        for failing in ("refused", "hanging"):
            with self.subTest(failing), mock.patch.object(FakeTwitch, failing, {"token-1"}):
                FakeEventSub.made = []
                connection = self.connection()
                with self.assertLogs("bot.twitchconnection", "WARNING") as logs:
                    connection.start()
                    await until(lambda: any("one" in line for line in logs.output))
                    await until(lambda: any(e.callback for e in FakeEventSub.made))
                self.assertIsNotNone(self.manager.chat)
                self.assertEqual(list(self.ctx.channel_twitches), ["2"])
                await connection.stop()
                self.assert_disconnected()

    async def test_login_pages_take_turns(self):
        """One account nobody can log in to must not keep the others' page from showing."""
        self.enterContext(mock.patch.object(twitchconnection, "LOGIN_TURN", 0.05))
        self.tokens = {"99": "token-99"}
        self.connection().start()
        await until(lambda: len(FakeAuthenticator.made) >= 2)
        self.assertTrue(FakeAuthenticator.made[0].stopped)
        FakeAuthenticator.made[1].tokens.set_result(("token-2", "refresh"))
        await until(lambda: "2" in self.ctx.channel_twitches)

    async def test_refused_messages(self):
        """Chat stays connected while Twitch refuses what the bot says in it."""
        self.connection().start()
        await until(lambda: self.manager.chat)
        notice, = FakeChat.made[0].handlers[ChatEvent.NOTICE]
        refusals = self.manager.chat_refusals

        async def say(msg_id, room="One"):
            await notice(SimpleNamespace(msg_id=msg_id, _room_name=room, message="no"))

        await say("msg_ratelimit")
        self.assertFalse(refusals.refuses("one"))
        with self.assertLogs("bot.twitchconnection", "WARNING") as logs:
            await say("msg_banned")
            await say("msg_banned")
        self.assertEqual(len(logs.output), 1)
        self.assertEqual((refusals.refuses("ONE"), refusals.refuses("two")), (True, False))
        with self.assertLogs("bot.twitchconnection", "WARNING"):
            await say("msg_user_has_consequence")
        self.assertTrue(refusals.refuses("two"))

    async def test_secrets_stay_out_of_the_log(self):
        error = RuntimeError(f"403, url='https://id.twitch.tv/oauth2/token?client_id=a&client_secret={SECRET}&code=x'")
        self.assertNotIn(SECRET, describe(error))
        self.assertIn("403", describe(error))
        self.assertEqual(describe(TwitchUnavailable("why")), "why")


class StartingTheTowns(ConnectionCase):
    async def test_a_real_manager_runs_without_chat(self):
        """As `main.py` starts them: the towns first, with chat None, and Twitch beside them."""
        FakeTwitch.hanging = {"token-99"}
        with mock.patch.object(ravenfallchannel.RFChannel, "load_scroll_queue", mock.AsyncMock()):
            manager = RFChannelManager(self.channels, None, mock.Mock(), self.ctx.channel_twitches)
            self.manager = manager
            self.connection().start()
            town = manager.channels[0]
            routines = [
                name for name in dir(ravenfallchannel.RFChannel)
                if name.endswith("_routine") and hasattr(getattr(town, name), "start")
            ]
            with mock.patch.multiple(town, **{name: mock.Mock() for name in routines}):
                await asyncio.wait_for(town.start(), 1)
                town.update_events_routine.start.assert_called_once()
                self.assertFalse(town.has_chat)
                await town.send_chat_message("hello")
                await town.send_announcement("hello")
                FakeTwitch.hanging = set()
            manager.chat = chat = ready_chat()
            self.assertTrue(town.has_chat)  # chat that comes up later is picked up
            with mock.patch.object(town, "monitor_ravenfall_command", mock.AsyncMock()):
                await town.send_chat_message("hello")
            chat.send_message.assert_awaited_once_with("one", "hello", reply_id=None)
            self.assertFalse(manager.channels[2].has_chat)  # Kick


class TownWithoutChat(AsyncTestCase):
    """A town set to Twitch while the bot isn't in its chat."""

    def setUp(self):
        set_env(self, BOT_USER_ID="99", RAVENBOT_USER_ID="50", OWNER_TWITCH_USERNAME="owner")
        self.town = make_town()
        self.town.manager.chat = None
        for name in ("record_user", "record_sender_data", "record_character", "fetch_training"):
            setattr(self.town, name, mock.AsyncMock())

    def test_has_chat(self):
        self.assertFalse(self.town.has_chat)
        chat = self.town.manager.chat = ready_chat()
        self.assertTrue(self.town.has_chat)
        for attribute, value in (
            ("is_ready", False), ("is_connected", lambda: False), ("is_in_room", lambda _name: False),
        ):
            with self.subTest(attribute), mock.patch.object(chat, attribute, value):
                self.assertFalse(self.town.has_chat)

    def test_has_chat_while_twitch_refuses_messages(self):
        now = 0.0
        refusals = self.town.manager.chat_refusals = twitchconnection.ChatRefusals(lambda: now)
        self.town.manager.chat = ready_chat()
        self.assertTrue(self.town.has_chat)
        name = self.town.channel_name
        for channel in (name, twitchconnection.ChatRefusals.EVERYWHERE):
            with self.subTest(channel):
                now += 100_000
                self.assertEqual(refusals.add(channel), 600)
                self.assertFalse(self.town.has_chat)
                self.assertEqual(refusals.add(channel), 0)
                for length in (1200, 2400, 3600, 3600):
                    now = refusals._refused[channel][0]
                    self.assertTrue(self.town.has_chat)  # tries again
                    self.assertEqual(refusals.add(channel), length)
                    self.assertFalse(self.town.has_chat)
                now += 3600
                self.assertTrue(self.town.has_chat)
        now += 100_000
        refusals.add("another")
        self.assertTrue(self.town.has_chat)

    async def test_the_game_gets_the_commands_the_bot_would_answer(self):
        town = self.town
        town.island_info_requests = []
        sender = {
            "PlatformId": "5", "Username": "viewer", "DisplayName": "Viewer", "Color": "", "Platform": "twitch",
            "IsModerator": False, "IsBroadcaster": False,
        }
        for identifier, content in (
            ("inspect", '""'), ("get_loot", '""'), ("tower_command", '"close"'),
            ("tower_command", '"rush stop"'), ("set_player_scale", "2"),
        ):
            message = {"Identifier": identifier, "Sender": sender, "Content": content, "CorrelationId": "c"}
            started = time.monotonic()
            self.assertEqual(await town.process_ravenbot_message(dict(message), TO_GAME), message)
            self.assertLess(time.monotonic() - started, 0.5)
            if identifier in ("inspect", "get_loot"):
                town.manager.chat = ready_chat()
                self.assertIsNone(await town.process_ravenbot_message(dict(message), TO_GAME))
                town.manager.chat = None

    async def test_ravenbot_is_not_blamed_for_a_missing_chat(self):
        town = self.town
        town.manager.middleman_connected = False
        waits = town.twitch_message_waiter.wait_for_message = mock.AsyncMock(return_value=None)
        self.assertFalse(await town._await_ravenbot_response("!ping", 0.01, None))
        waits.assert_not_awaited()

        async def chat_goes_away(**_kwargs):
            town.manager.chat = None

        town.manager.chat = ready_chat()
        town.twitch_message_waiter.wait_for_message = chat_goes_away
        self.assertFalse(await town._await_ravenbot_response("!ping", 0.01, None))
        town.restart_ravenbot.assert_not_awaited()
        self.assertEqual(town.ravenbot_restart_attempts["count"], 0)

    async def test_dropped_messages_are_not_tracked(self):
        fallback = self.town.ravenbot_fallback = mock.Mock(flush=mock.AsyncMock())
        self.town.expect_ravenbot_chat({})
        await type(self.town).ravenbot_fallback_routine._coro(self.town)
        fallback.expect.assert_not_called()
        fallback.flush.assert_not_awaited()

    async def test_streamer_commands_go_to_the_game(self):
        send = mock.AsyncMock(return_value={"success": True})
        self.town.streamer_sender = mock.AsyncMock(return_value={"Username": "town"})
        with mock.patch("bot.townlink.TownLink.send_to_game", send):
            await self.town.run_streamer_command("tower rush stop", "tower_command", "rush stop")
        send.assert_awaited_once()
        self.town.send_chat_message.assert_not_awaited()

    async def test_scrolls_paid_with_a_redeem(self):
        item = ravenfallchannel.QueuedScroll(ravenfallchannel.ScrollType.RAID, "reward", "redemption", "5", 0)
        with self.assertLogs("bot.ravenfallchannel", "WARNING") as logs:
            await self.town._refund_scroll(item)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("no Twitch login", logs.output[0])
        twitch = self.town.manager.twitches["1"] = mock.Mock(update_redemption_status=mock.AsyncMock())
        await self.town._refund_scroll(item)
        twitch.update_redemption_status.assert_awaited_once()


class LookupsWithoutTwitch(AsyncTestCase):
    async def test_ban_lookup(self):
        with self.assertNoLogs("bot.commands.bans", "WARNING"):
            self.assertIsNone(await lookup_twitch_id(GlobalContext(), "someone"))

    async def test_items_viewer_lookup_uses_the_users_seen_before(self):
        found: list = [12]
        session = mock.AsyncMock()
        session.execute.return_value = mock.Mock(scalar_one_or_none=lambda: found[0])
        opened = mock.MagicMock()
        opened.return_value.__aenter__.return_value = session
        get_characters = mock.AsyncMock(return_value=[])
        with (
            mock.patch("database.session.get_async_session", opened),
            mock.patch("utils.charutils.get_characters", get_characters),
        ):
            ctx = GlobalContext()
            lookup = viewerlookup.make_viewer_lookup(ctx, "token")
            self.assertEqual(await lookup("someone"), {"login": "someone", "chars": []})
            get_characters.assert_awaited_once_with(None, ctx.ravennest, user_id="12")
            found[0] = None
            self.assertIn("isn't connected to Twitch", (await lookup("stranger"))["error"])
