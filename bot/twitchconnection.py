"""The bot's Twitch connection: the logins, chat and the channel point redeems.

It runs beside the towns, which never wait for it: `main.py` starts the towns, then
`TwitchConnection.start()`. Until chat is ready, and whenever it's down, `global_ctx.bot_twitch`,
`global_ctx.twitch_chat` and `manager.chat` are None, and `RFChannel.has_chat` is False.

- `TWITCH_ENABLED=0` leaves Twitch alone completely.
- A login Twitch refuses (or one that was never made) needs a person: the log has a link to open
  on this machine, and only that login waits for it.
- Anything else that fails or takes too long is tried again, with longer and longer waits.

twitchAPI's `start()` methods block, forever if their connection never comes up, so they run
in daemon threads with a time limit. Their socket threads are then daemons too, and can't keep
a bot that's shutting down alive.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Coroutine

from twitchAPI import helper
from twitchAPI.chat import Chat, ChatMessage, EventData, NoticeEvent
from twitchAPI.eventsub.websocket import EventSubWebsocket
from twitchAPI.oauth import UserAuthenticator
from twitchAPI.twitch import Twitch
from twitchAPI.type import (
    AuthScope,
    ChatEvent,
    InvalidRefreshTokenException,
    InvalidTokenException,
    MissingScopeException,
    UnauthorizedException,
)

import database.utils as db_utils
from bot.commands.event_sources import TwitchAPIEventSource
from database.session import get_async_session

if TYPE_CHECKING:
    from twitchAPI.object.eventsub import ChannelPointsCustomRewardRedemptionAddEvent

    from bot.commands.event_manager import EventManager
    from bot.commands.global_context import GlobalContext
    from bot.config import ChannelConfig, Settings
    from bot.ravenfallmanager import RFChannelManager

logger = logging.getLogger(__name__)

TWITCH_APP_SCOPES = [
    AuthScope.USER_WRITE_CHAT
]
TWITCH_BOT_USER_SCOPES = [
    AuthScope.CHAT_READ,
    AuthScope.CHAT_EDIT,
    AuthScope.USER_BOT,
    AuthScope.USER_WRITE_CHAT,
    AuthScope.MODERATOR_MANAGE_ANNOUNCEMENTS,
]
TWITCH_CHANNEL_SCOPES = [
    AuthScope.CHANNEL_MANAGE_REDEMPTIONS,
    AuthScope.CHANNEL_BOT
]

REQUEST_TIMEOUT = 30  # one call to Twitch, in seconds
CHAT_READY_TIMEOUT = 45  # chat accepting the login, once started
CHAT_DOWN_LIMIT = 300  # the library reconnects by itself; after this long, start over
WATCH_INTERVAL = 5
RETRY_FIRST = 60
RETRY_MAX = 1800
REFUSED_FIRST = 600  # how long a town counts as without chat once Twitch refuses a message there
REFUSED_MAX = 3600
LOGIN_TURN = 1800  # how long a login page stays up while another account's is waiting for its turn
STOP_TIMEOUT = 8

# What Twitch answers (msg-id) when it doesn't post the bot's message: in this channel, and anywhere
CHANNEL_REFUSALS = frozenset(("msg_channel_suspended", "msg_channel_has_consequence", "msg_banned"))
ACCOUNT_REFUSALS = frozenset(("msg_user_has_consequence",))
# Twitch says no to the login itself, so trying it again is no use
LOGIN_REFUSED = (
    InvalidTokenException, MissingScopeException, InvalidRefreshTokenException, UnauthorizedException,
)
SWITCH_OFF_HINT = "To run without Twitch, set TWITCH_ENABLED=0 in .env and restart the bot."


class TwitchUnavailable(Exception):
    """Twitch can't be used right now; the message says why."""


def describe(error: BaseException) -> str:
    """An error for the log. aiohttp puts the whole URL in some, and Twitch's hold the app secret."""
    if isinstance(error, TimeoutError) and not str(error):
        return "Twitch took too long to answer"
    text = re.sub(r"\?[^\s'\")]*", "?...", str(error)).strip()
    if isinstance(error, TwitchUnavailable):
        return text
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


async def call_in_thread(func: Callable[[], Any], timeout: float) -> Any:
    """Runs a blocking call in a daemon thread. Unlike `asyncio.to_thread`, a call that
    never returns doesn't stop the process from exiting."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()

    def finish(result: Any, error: BaseException | None) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def run() -> None:
        result, error = None, None
        try:
            result = func()
        except BaseException as e:
            error = e
        try:
            loop.call_soon_threadsafe(finish, result, error)
        except RuntimeError:
            pass  # the loop has closed

    threading.Thread(target=run, name="twitch-call", daemon=True).start()
    return await asyncio.wait_for(future, timeout)


class ChatRefusals:
    """Where Twitch refuses the bot's messages while chat itself stays connected.

    Those towns count as without chat (`RFChannel.has_chat`), so the game's messages reach RavenBot
    instead of being replaced by ones nobody sees. After a while the bot tries again, and a town
    that's still refused gets twice as long, up to an hour. Used from the chat's thread and the bot's.
    """

    EVERYWHERE = ""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._refused: dict[str, tuple[float, float]] = {}  # channel -> until when, for how long

    def add(self, channel: str) -> float:
        """Notes a refusal. Returns for how long, 0 if the channel was already refused."""
        channel, now = channel.lower(), self._clock()
        with self._lock:
            until, length = self._refused.get(channel, (float("-inf"), 0.0))
            if now < until:
                return 0
            # Refused soon after it was tried again: nothing changed
            length = min(length * 2, REFUSED_MAX) if now - until < REFUSED_MAX else REFUSED_FIRST
            self._refused[channel] = (now + length, length)
            return length

    def refuses(self, channel: str) -> bool:
        now = self._clock()
        with self._lock:
            return any(
                now < self._refused[key][0] for key in (channel.lower(), self.EVERYWHERE) if key in self._refused
            )


class TwitchConnection:
    def __init__(
        self,
        global_ctx: GlobalContext,
        event_manager: EventManager,
        manager: RFChannelManager,
        channels: list[ChannelConfig],
        settings: Settings,
    ):
        self.global_ctx = global_ctx
        self.event_manager = event_manager
        self.manager = manager
        self.channels = channels
        self.settings = settings
        self._task: asyncio.Task | None = None
        # Every login page uses the same port
        self._login_lock = asyncio.Lock()
        self._logins_waiting = 0
        # Kept when chat reconnects: that doesn't lift a ban
        self.refusals = manager.chat_refusals = ChatRefusals()

    def start(self) -> None:
        """Connects in the background."""
        if not self.settings.twitch_enabled:
            logger.info("Twitch is switched off (TWITCH_ENABLED): no chat, commands or redeems")
            return
        if not self.settings.bot_user_id:
            logger.error(f"Not connecting to Twitch: BOT_USER_ID isn't set. {SWITCH_OFF_HINT}")
            return
        self._task = asyncio.create_task(
            self._keep_trying("Twitch chat", self._connect_once), name="twitch-connection",
        )

    async def stop(self) -> None:
        """Disconnects. Safe to call when Twitch is off or never connected."""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        _done, pending = await asyncio.wait({task}, timeout=STOP_TIMEOUT * 3)
        if pending:
            logger.error("Twitch took too long to disconnect")

    async def _keep_trying(self, what: str, connect: Callable[[], Coroutine]) -> None:
        """Runs `connect`, which only returns or raises once it has failed, over and over."""
        delay = RETRY_FIRST
        while True:
            started = time.monotonic()
            try:
                await connect()
                reason = "the connection was lost"
            except Exception as e:
                reason = describe(e)
            if time.monotonic() - started > RETRY_MAX:
                delay = RETRY_FIRST  # it worked for a while
            logger.warning(
                f"{what} isn't available: {reason}. The towns run without it. "
                f"Trying again in {delay / 60:.0f} min. {SWITCH_OFF_HINT}"
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, RETRY_MAX)

    # Chat

    async def _connect_once(self) -> None:
        """Logs the bot in and keeps chat and the redeems up. Returns when chat stays down."""
        twitch = await self._log_in(self.settings.bot_user_id, "the bot's account", TWITCH_BOT_USER_SCOPES)
        chat: Chat | None = None
        source: TwitchAPIEventSource | None = None
        redeems: list[asyncio.Task] = []
        try:
            bot_user = await asyncio.wait_for(helper.first(twitch.get_users()), REQUEST_TIMEOUT)
            if bot_user is None:
                raise TwitchUnavailable("Twitch accepts the bot's login but has no such user, it may be banned")

            chat = await asyncio.wait_for(self._create_chat(twitch), REQUEST_TIMEOUT)
            await self._start_chat(chat)

            admin_uids = {self.settings.bot_user_id, self.settings.owner_twitch_id}
            source = TwitchAPIEventSource(chat, twitch, self.global_ctx.channel_twitches, bot_user, admin_uids)
            self.event_manager.add_event_source(source)
            self.global_ctx.bot_twitch = twitch
            self.global_ctx.twitch_chat = chat
            self.manager.chat = chat
            self._listen_to_messages(chat, source)

            redeems = [
                asyncio.create_task(
                    self._keep_trying(
                        f"{channel.channel_name}'s redeems",
                        lambda channel=channel: self._redeems_once(channel, source),
                    ),
                    name=f"twitch-redeems-{channel.channel_name}",
                )
                for channel in self.channels
                if channel.channel_points_redeems and channel.on_twitch
            ]
            await self._watch_chat(chat)
        finally:
            self.manager.chat = None
            self.global_ctx.twitch_chat = None
            self.global_ctx.bot_twitch = None
            for task in redeems:
                task.cancel()
            await asyncio.gather(*redeems, return_exceptions=True)
            if chat is not None:
                await self._stop_chat(chat)
            if source is not None:
                self.event_manager.remove_event_source(source)
            await twitch.close()

    async def _create_chat(self, twitch: Twitch) -> Chat:
        return await Chat(twitch, initial_channel=[x.channel_name for x in self.channels if x.on_twitch])

    async def _start_chat(self, chat: Chat) -> None:
        async def on_ready(_event: EventData) -> None:
            logger.info("Twitch chat is ready")

        chat.register_event(ChatEvent.READY, on_ready)
        await call_in_thread(chat.start, REQUEST_TIMEOUT)
        deadline = time.monotonic() + CHAT_READY_TIMEOUT
        while not chat.is_ready:
            if time.monotonic() > deadline:
                raise TwitchUnavailable("Twitch chat didn't accept the bot's login")
            await asyncio.sleep(0.1)

    def _listen_to_messages(self, chat: Chat, source: TwitchAPIEventSource) -> None:
        async def on_message(message: ChatMessage) -> None:
            # Run together, so a slow command can't make the town miss the reply it's watching for
            for result in await asyncio.gather(
                source.on_message(message),
                self.manager.event_twitch_message(message),
                return_exceptions=True,
            ):
                if isinstance(result, Exception):
                    logger.error(f"Error handling chat message: {result}", exc_info=result)

        chat.register_event(ChatEvent.MESSAGE, on_message)
        chat.register_event(ChatEvent.NOTICE, self._on_notice)

    async def _on_notice(self, notice: NoticeEvent) -> None:
        if notice.msg_id in ACCOUNT_REFUSALS:
            channel, where = ChatRefusals.EVERYWHERE, "any channel"
        elif notice.msg_id in CHANNEL_REFUSALS:
            channel = where = notice._room_name  # `room` is None for a room the library doesn't know
        else:
            return
        seconds = self.refusals.add(channel)
        if seconds:
            logger.warning(
                f"Twitch refuses the bot's messages in {where} ({notice.msg_id}: {notice.message}). "
                f"The bot acts as if it had no chat there for {seconds / 60:.0f} min, then tries again"
            )

    async def _watch_chat(self, chat: Chat) -> None:
        """Returns once chat has been down for longer than the library needs to reconnect."""
        last_up = time.monotonic()
        while time.monotonic() - last_up < CHAT_DOWN_LIMIT:
            await asyncio.sleep(WATCH_INTERVAL)
            if chat.is_ready and chat.is_connected():
                last_up = time.monotonic()

    async def _stop_chat(self, chat: Chat) -> None:
        try:
            await call_in_thread(chat.stop, STOP_TIMEOUT)
        except Exception as e:
            chat._closing = True  # stop() fails on a chat that never connected, and leaves its thread running
            logger.warning(f"Twitch chat didn't stop cleanly: {describe(e)}")

    # Redeems

    async def _redeems_once(self, channel: ChannelConfig, source: TwitchAPIEventSource) -> None:
        """Listens for one channel's redeems. Only returns by raising."""
        async def on_redeem(redemption: ChannelPointsCustomRewardRedemptionAddEvent) -> None:
            await source.on_channel_point_redemption(redemption.event)

        twitch = await self._log_in(channel.channel_id, channel.channel_name, TWITCH_CHANNEL_SCOPES)
        eventsub: EventSubWebsocket | None = None
        try:
            self.global_ctx.channel_twitches[channel.channel_id] = twitch
            eventsub = EventSubWebsocket(twitch)
            await call_in_thread(eventsub.start, REQUEST_TIMEOUT)
            await asyncio.wait_for(
                eventsub.listen_channel_points_custom_reward_redemption_add(channel.channel_id, on_redeem),
                REQUEST_TIMEOUT,
            )
            logger.info(f"Listening for redeems in {channel.channel_name}")
            await asyncio.Event().wait()
        finally:
            self.global_ctx.channel_twitches.pop(channel.channel_id, None)
            if eventsub is not None:
                try:
                    await asyncio.wait_for(eventsub.stop(), STOP_TIMEOUT)
                except Exception as e:
                    eventsub._closing = True  # as in _stop_chat
                    logger.warning(f"{channel.channel_name}'s redeems didn't stop cleanly: {describe(e)}")
            await twitch.close()

    # Logins

    async def _log_in(self, user_id: str, name: str, scopes: list[AuthScope]) -> Twitch:
        """A Twitch client with the account's saved login. If Twitch refuses it, waits for a person to log in.

        Raises for anything else, like Twitch not answering: the saved login may still be good.
        """
        async with get_async_session() as session:
            access_token, refresh_token = await db_utils.get_tokens(session, user_id)
        if access_token is None:
            logger.warning(f"There's no saved Twitch login for {name}")
        else:
            try:
                return await self._client(access_token, refresh_token, scopes)
            except LOGIN_REFUSED as e:
                logger.warning(f"Twitch refused the saved login of {name}: {describe(e)}")

        while True:
            access_token, refresh_token = await self._ask_for_login(name, scopes)
            try:
                twitch = await self._client(access_token, refresh_token, scopes)
            except LOGIN_REFUSED as e:
                logger.warning(f"Twitch refused the new login of {name}: {describe(e)}")
                continue
            try:
                user = await asyncio.wait_for(helper.first(twitch.get_users()), REQUEST_TIMEOUT)
                if user is not None and user.id == str(user_id):
                    async with get_async_session() as session:
                        await db_utils.update_tokens(session, user.id, access_token, refresh_token, user.login)
                    logger.info(f"Saved the new Twitch login of {name}")
                    return twitch
            except BaseException:
                await twitch.close()
                raise
            await twitch.close()
            logger.warning(f"That login was for another account, not {name} (user id {user_id}), please log in again")

    async def _client(self, access_token: str, refresh_token: str, scopes: list[AuthScope]) -> Twitch:
        twitch = await self._app_client()
        try:
            await asyncio.wait_for(
                twitch.set_user_authentication(access_token, scopes, refresh_token), REQUEST_TIMEOUT,
            )
        except BaseException:
            await twitch.close()
            raise
        return twitch

    async def _app_client(self) -> Twitch:
        async def create() -> Twitch:
            return await Twitch(
                self.settings.twitch_app_id, self.settings.twitch_app_secret,
                target_app_auth_scope=TWITCH_APP_SCOPES,
            )

        try:
            return await asyncio.wait_for(create(), REQUEST_TIMEOUT)
        except LOGIN_REFUSED as e:
            raise TwitchUnavailable(
                f"Twitch refused the app, check TWITCH_APP_ID and TWITCH_APP_SECRET ({describe(e)})"
            ) from None

    async def _ask_for_login(self, name: str, scopes: list[AuthScope]) -> tuple[str, str]:
        """Waits, for days if need be, until someone logs in to the account. One account at a time."""
        self._logins_waiting += 1
        try:
            while True:
                async with self._login_lock:
                    tokens = await self._show_login_page(name, scopes)
                if tokens is not None:
                    return tokens
        finally:
            self._logins_waiting -= 1

    async def _show_login_page(self, name: str, scopes: list[AuthScope]) -> tuple[str, str] | None:
        """The new tokens, or None if nobody logged in and another account is waiting for its turn."""
        shown = asyncio.Event()

        async def show(url: str) -> None:
            shown.set()
            logger.warning(
                f"Twitch needs a new login for {name}. Open this link on the bot's machine and log in "
                f"to that account: {url}  The towns run without it until then. {SWITCH_OFF_HINT}"
            )

        auth = UserAuthenticator(await self._app_client(), scopes, True)
        login = asyncio.create_task(auth.authenticate(use_browser=False, auth_url_callback=show))
        try:
            waiting = asyncio.create_task(shown.wait())
            try:
                await asyncio.wait({login, waiting}, timeout=REQUEST_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
            finally:
                waiting.cancel()
            if not shown.is_set() and not login.done():
                raise TwitchUnavailable(f"the login page couldn't be opened, port {auth.port} may be in use")
            while True:
                done, _ = await asyncio.wait({login}, timeout=LOGIN_TURN)
                if done:
                    return login.result()
                if self._logins_waiting > 1:
                    return None
        finally:
            login.cancel()
            auth.stop()
            await asyncio.gather(login, return_exceptions=True)
            # Its server takes a moment to let go of the port
            thread = getattr(auth, "_thread", None)
            if thread is not None:
                try:
                    await call_in_thread(thread.join, 3)
                except TimeoutError:
                    pass
