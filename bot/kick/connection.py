"""The bot's Kick connection: the towns' logins, sending chat and receiving it.

Like Twitch's (`bot/twitchconnection.py`) it runs beside the towns, which never wait for it, and
each town's part runs on its own. It's off unless `KICK_ENABLED=1`. Received chat goes to the
listeners; nothing runs commands from it yet, and `RFChannel.has_chat` doesn't know about Kick.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from dataclasses import dataclass
from typing import Callable, Coroutine

from bot import sitepush
from bot.config import ChannelConfig, Settings
from bot.kick.api import KickApi, KickError
from bot.kick.auth import AppToken, ChannelLogin, KickLoginNeeded
from bot.kick.login import LoginPages, parse_redirect_uri
from bot.kick.receiver import EventListener, KickReceiver, MessageListener
from bot.kick.sending import ChannelSender, SendResult, SendStatus
from bot.kick.subscriptions import Subscriptions

logger = logging.getLogger(__name__)

RETRY_FIRST = 60
RETRY_MAX = 1800
CHECK_LOGIN_EVERY = 300
CHECK_SUBSCRIPTIONS_EVERY = 600
STOP_TIMEOUT = 8


@dataclass(frozen=True)
class _Town:
    config: ChannelConfig
    login: ChannelLogin
    sender: ChannelSender

    @property
    def name(self) -> str:
        return self.login.town


def kick_channels(channels: list[ChannelConfig]) -> list[ChannelConfig]:
    """The towns the bot can chat in on Kick, with a warning for those that are set up wrong."""
    found: dict[str, ChannelConfig] = {}
    for channel in channels:
        if not channel.on_kick:
            continue
        user_id = channel.kick_user_id
        if not user_id:
            logger.warning(f"{channel.channel_name} is on Kick but has no kick_user_id in channels.json: no Kick chat there")
        elif not (user_id.isascii() and user_id.isdigit() and str(int(user_id)) == user_id and len(user_id) < 19):
            logger.error(f"{channel.channel_name}'s kick_user_id isn't a Kick user id: {user_id}")
        elif user_id in found:
            logger.error(f"{channel.channel_name} has the same kick_user_id as {found[user_id].channel_name}: no Kick chat there")
        else:
            found[user_id] = channel
    return list(found.values())


class KickConnection:
    def __init__(self, channels: list[ChannelConfig], settings: Settings, *, api: KickApi | None = None):
        self.settings = settings
        self.api = api or KickApi(settings.kick_client_id, settings.kick_client_secret)
        self._channels = channels
        self._towns: dict[str, _Town] = {}  # by the town's own channel_id
        self._tasks: list[asyncio.Task[None]] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._receiver = KickReceiver(settings)
        self._stopping = False

    # Any thread or loop

    async def send(self, channel_id: str, text: str, *, reply_to: str | None = None) -> SendResult:
        """Says something in a town's Kick chat, and waits until it's posted or can't be.

        Never raises for what Kick does; see `SendResult`. A long text becomes several messages.
        Cancelling it (a timeout) takes back what isn't posted yet.

        Args:
            channel_id: The town's own key, `RFChannel.channel_id`.
            reply_to: The Kick message to answer (`IncomingMessage.message_id`).
        """
        return await asyncio.wrap_future(self.send_soon(channel_id, text, reply_to=reply_to))

    def send_soon(
        self, channel_id: str, text: str, *, reply_to: str | None = None,
    ) -> concurrent.futures.Future[SendResult]:
        """`send` without waiting: messages go out in the order of these calls."""
        town, loop = self._towns.get(str(channel_id)), self._loop
        error = "the town has no Kick chat" if town is None else "Kick isn't connected"
        if town is not None and loop is not None and not self._stopping:
            sending = town.sender.send(text, reply_to)
            try:
                return asyncio.run_coroutine_threadsafe(sending, loop)
            except RuntimeError:  # the loop has closed
                sending.close()
        future: concurrent.futures.Future[SendResult] = concurrent.futures.Future()
        future.set_result(SendResult(SendStatus.FAILED, error=error))
        return future

    def has_town(self, channel_id: str) -> bool:
        """Whether the bot chats in this town on Kick. Its login may still be missing."""
        return str(channel_id) in self._towns

    # Main loop

    def add_listener(self, listener: MessageListener) -> Callable[[], None]:
        """Calls `listener(message)` with every `IncomingMessage`, the bot's own too. Returns the removal."""
        return self._receiver.add_listener(listener)

    def add_event_listener(self, kind: str, listener: EventListener) -> Callable[[], None]:
        """Calls `listener(event)` for another of Kick's events (it must be in `subscriptions.WANTED`)."""
        return self._receiver.add_event_listener(kind, listener)

    def start(self) -> None:
        """Connects in the background. Logs what's wrong instead of raising: the bot runs without Kick."""
        try:
            self._start()
        except Exception:
            logger.exception("Kick couldn't be started")

    def _start(self) -> None:
        settings = self.settings
        if not settings.kick_enabled:
            return
        missing = [name for name, value in (
            ("KICK_CLIENT_ID", settings.kick_client_id), ("KICK_CLIENT_SECRET", settings.kick_client_secret),
        ) if not value]
        if missing:
            logger.error(f"Not connecting to Kick: {' and '.join(missing)} isn't set (docs/kick.md)")
            return
        try:
            parse_redirect_uri(settings.kick_redirect_uri)
        except ValueError as e:
            logger.error(f"Not connecting to Kick: KICK_REDIRECT_URI is wrong, {e}")
            return
        channels = kick_channels(self._channels)
        if not channels:
            logger.warning('Not connecting to Kick: no town in channels.json has "kick" in its platforms and a kick_user_id')
            return
        if not settings.kick_bot_user_id:
            logger.warning("KICK_BOT_USER_ID isn't set: the bot may not know its own messages in Kick chat")
        if not sitepush.enabled():
            logger.warning("The bot can write in Kick chat but not read it: that goes through the site, "
                           "which needs SITE_PUBLIC_URL and SITE_PUSH_TOKEN")

        self._loop = asyncio.get_running_loop()
        self._stopping = False
        pages = LoginPages(self.api, settings.kick_redirect_uri)
        for channel in channels:
            login = ChannelLogin(self.api, channel.kick_user_id, channel.channel_name.lower())
            town = _Town(channel, login, ChannelSender(self.api, login, on_sent=self._receiver.sent))
            self._towns[channel.channel_id] = town
            self._run(f"kick-login-{town.name}", lambda town=town: self._keep_login(town, pages))
            self._run(f"kick-sender-{town.name}", town.sender.run)
        subscriptions = Subscriptions(self.api, AppToken(self.api))
        self._run("kick-subscriptions", lambda: self._keep_subscriptions(subscriptions))
        self._receiver.set_towns(channels)
        sitepush.set_event_handler(self._receiver.handle)
        logger.info(f"Kick is on for {', '.join(x.name for x in self._towns.values())}")

    async def stop(self) -> None:
        """Disconnects. Safe to call when Kick is off or never connected."""
        self._stopping = True
        if self._loop is None:
            return
        sitepush.set_event_handler(None)
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        towns = list(self._towns.values())

        async def finish() -> None:
            await asyncio.gather(*tasks, return_exceptions=True)
            for town in towns:
                town.sender.close()
            await self._receiver.stop()
            await asyncio.gather(*(town.login.settle() for town in towns))

        try:
            await asyncio.wait_for(finish(), STOP_TIMEOUT)
        except asyncio.TimeoutError:
            logger.error("Kick took too long to disconnect")
        self._towns.clear()
        self._loop = None

    def _run(self, name: str, work: Callable[[], Coroutine]) -> None:
        self._tasks.append(asyncio.create_task(self._keep_running(name, work), name=name))

    async def _keep_running(self, name: str, work: Callable[[], Coroutine]) -> None:
        """Starts one part again if it breaks on something nobody thought of."""
        while True:
            try:
                await work()
            except Exception:
                logger.exception(f"{name} failed, starting it again in {RETRY_FIRST} s")
            await asyncio.sleep(RETRY_FIRST)

    async def _keep_login(self, town: _Town, pages: LoginPages) -> None:
        """Keeps a town's tokens fresh, and asks for a login when it needs one."""
        delay = RETRY_FIRST
        ready = False
        while True:
            try:
                await town.login.token()
                await town.login.save()
                if not ready:
                    logger.info(f"The bot is logged in to {town.name}'s Kick channel")
                ready, delay = True, RETRY_FIRST
                wait = CHECK_LOGIN_EVERY
            except KickLoginNeeded as e:
                ready = False
                logger.warning(
                    f"Kick needs a login for {town.name}: {e}. Open {pages.address.start_url} on the bot's "
                    "machine. The towns run without it until then."
                )
                try:
                    await pages.wait_for(town.login)
                    continue
                except KickError as e2:
                    logger.error(f"{town.name}: {e2}. Trying again in {delay / 60:.0f} min")
                    wait, delay = delay, min(delay * 2, RETRY_MAX)
            except KickError as e:
                logger.warning(f"{town.name}'s Kick login: {e}. Trying again in {delay / 60:.0f} min")
                wait, delay = delay, min(delay * 2, RETRY_MAX)
            await asyncio.sleep(wait)

    async def _keep_subscriptions(self, subscriptions: Subscriptions) -> None:
        """Makes sure Kick sends every town's chat, now and every ten minutes."""
        problems: dict[str, str] = {}
        delay = RETRY_FIRST
        while True:
            failed = False
            for town in self._towns.values():
                try:
                    added = await subscriptions.ensure(town.login.kick_user_id)
                except KickError as e:
                    failed = True
                    if problems.get(town.name) != str(e):
                        logger.warning(f"Kick may not send {town.name}'s chat: {e}")
                    problems[town.name] = str(e)
                    continue
                if added:
                    logger.info(f"Asked Kick to send {town.name}'s {', '.join(added)}")
                elif town.name in problems:
                    logger.info(f"Kick sends {town.name}'s chat again")
                problems.pop(town.name, None)
            await asyncio.sleep(delay if failed else CHECK_SUBSCRIPTIONS_EVERY)
            delay = min(delay * 2, CHECK_SUBSCRIPTIONS_EVERY) if failed else RETRY_FIRST
