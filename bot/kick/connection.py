"""The bot's Kick connection: the towns' logins, sending chat and receiving it.

Like Twitch's (`bot/twitchconnection.py`) it runs beside the towns, which never wait for it, and
each town's part runs on its own. It's off unless `KICK_ENABLED=1`. Received chat goes to the
listeners: the commands (`KickEventSource`) and the towns (`RFChannelManager.event_kick_message`).
`can_chat` says where the bot can take part in chat right now, which is what `RFChannel.has_chat` asks.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import time
from dataclasses import dataclass
from typing import Callable, Coroutine

from bot import sitepush
from bot.config import ChannelConfig, Settings
from bot.kick.api import KickApi, KickError
from bot.kick.auth import AppToken, ChannelLogin, KickLoginNeeded
from bot.kick.events import CHAT_MAX_AGE_S
from bot.kick.login import LoginPages, parse_redirect_uri
from bot.kick.receiver import EventListener, KickReceiver, MessageListener
from bot.kick.sending import ChannelSender, SendResult, SendStatus
from bot.kick.subscriptions import Subscriptions, extra_events

logger = logging.getLogger(__name__)

RETRY_FIRST = 60
RETRY_MAX = 1800
CHECK_LOGIN_EVERY = 300
CHECK_SUBSCRIPTIONS_EVERY = 600
STOP_TIMEOUT = 8
WATCH_EVERY = 5
# The site keeps chat for the bot this long, so a restart of either loses nothing
SITE_GONE_S = CHAT_MAX_AGE_S
# Everything the bot posts comes back as an event. When this many messages in a row haven't, with
# nothing else heard since the first, Kick's events don't reach the bot. It tries again after a while.
UNHEARD = 3
UNHEARD_S = 90.0
UNHEARD_RETRY_S = 600.0


@dataclass(eq=False)
class _Town:
    config: ChannelConfig
    login: ChannelLogin
    sender: ChannelSender
    subscribed: bool = False  # Kick has said it sends us this channel's chat
    unheard: int = 0  # messages posted since the last one that came from Kick
    unheard_since: float = 0.0
    trouble: str | None = None  # why the bot can't chat here, as last logged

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

    def login_of(self, channel_id: str) -> ChannelLogin | None:
        """A town channel's login, for `api` calls about the channel. Use it on the main loop."""
        town = self._towns.get(str(channel_id))
        return town.login if town is not None else None

    def has_town(self, channel_id: str) -> bool:
        """Whether the bot chats in this town on Kick. Its login may still be missing."""
        return str(channel_id) in self._towns

    def can_chat(self, channel_id: str) -> bool:
        """Whether the bot can write in a town's Kick chat and, as far as it knows, reads it too.

        It can change at any moment. A site that's gone for less than a minute doesn't change it:
        what was said meanwhile still arrives.
        """
        town = self._towns.get(str(channel_id))
        return town is not None and self._trouble(town) is None

    def _trouble(self, town: _Town) -> str | None:
        """Why the bot can't chat in a town, None if it can."""
        if self._loop is None or self._stopping:
            return "Kick isn't connected"
        if not town.login.works:
            return "there's no working login for the channel"
        if town.sender.refused:
            return "Kick refuses what the bot says there"
        if not town.subscribed:
            return "Kick hasn't agreed to send its chat"
        site = sitepush.publisher()
        if site is None or not site.connected_within(SITE_GONE_S):
            return "the site, which passes on its chat, isn't connected"
        if town.unheard >= UNHEARD and UNHEARD_S < time.monotonic() - town.unheard_since < UNHEARD_RETRY_S:
            return "nothing said there reaches the bot, not even its own messages"
        return None

    def has_seen(self, message_id: str | None) -> bool:
        """Whether this is the id of a message that came from Kick's chat."""
        return bool(message_id) and self._receiver.has_seen(str(message_id))

    @property
    def bot_kick_id(self) -> str:
        """The Kick id of the account the bot's messages come from, "" while it isn't known."""
        return self._receiver.own_kick_id

    @property
    def bot_name(self) -> str:
        """That account's name, "" until the bot has seen a message of its own."""
        return self._receiver.own_name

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
            logger.warning("KICK_BOT_USER_ID isn't set. The bot logs the id here once it has said something in Kick chat")
        if not sitepush.enabled():
            logger.warning("The bot can write in Kick chat but not read it: that goes through the site, "
                           "which needs SITE_PUBLIC_URL and SITE_PUSH_TOKEN")

        self._loop = asyncio.get_running_loop()
        self._stopping = False
        pages = LoginPages(self.api, settings.kick_redirect_uri)
        for channel in channels:
            login = ChannelLogin(self.api, channel.kick_user_id, channel.channel_name.lower())
            sender = ChannelSender(self.api, login, on_sent=lambda x, key=channel.channel_id: self._sent(key, x))
            town = _Town(channel, login, sender)
            self._towns[channel.channel_id] = town
            self._run(f"kick-login-{town.name}", lambda town=town: self._keep_login(town, pages))
            self._run(f"kick-sender-{town.name}", town.sender.run)
        subscriptions = Subscriptions(self.api, AppToken(self.api))
        self._run("kick-subscriptions", lambda: self._keep_subscriptions(subscriptions))
        self._run("kick-watch", self._watch)
        self._receiver.is_posting = self._is_posting
        self._receiver.on_heard = self._heard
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

    def _sent(self, channel_id: str, message_id: str) -> None:
        town = self._towns.get(channel_id)
        # One that's back already was heard
        if town is not None and not self._receiver.has_seen(message_id):
            now = time.monotonic()
            if not town.unheard or now - town.unheard_since >= UNHEARD_RETRY_S:
                town.unheard, town.unheard_since = 0, now
            town.unheard += 1
        self._receiver.sent(message_id)

    def _heard(self, channel_id: str) -> None:
        if town := self._towns.get(channel_id):
            town.unheard = 0

    def _is_posting(self, channel_id: str, text: str) -> bool:
        town = self._towns.get(channel_id)
        return town is not None and bool(text) and town.sender.posting == text

    async def _watch(self) -> None:
        """Logs when the bot can chat in a town and when it can't any more."""
        for town in self._towns.values():
            town.trouble = "the bot just started"
        while True:
            site = sitepush.publisher()
            for town in self._towns.values():
                if site is None or not site.connected_within(0):
                    town.unheard = 0  # it says nothing about Kick
                trouble = self._trouble(town)
                if trouble == town.trouble:
                    continue
                if trouble is None:
                    logger.info(f"The bot chats in {town.name} on Kick")
                else:
                    logger.log(
                        logging.WARNING if town.trouble is None else logging.INFO,
                        f"No Kick chat in {town.name}: {trouble}. RavenBot answers there without the bot",
                    )
                town.trouble = trouble
            await asyncio.sleep(WATCH_EVERY)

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
                    # Stays when a later check fails: Kick ends a subscription after a day, not at once
                    town.subscribed = True
                    if extra := extra_events(town.config):
                        added += await subscriptions.ensure(town.login.kick_user_id, extra)
                except KickError as e:
                    failed = True
                    if problems.get(town.name) != str(e):
                        logger.warning(f"Kick may not send everything from {town.name}: {e}")
                    problems[town.name] = str(e)
                    continue
                if added:
                    logger.info(f"Asked Kick to send {town.name}'s {', '.join(added)}")
                elif town.name in problems:
                    logger.info(f"Kick sends everything from {town.name} again")
                problems.pop(town.name, None)
            await asyncio.sleep(delay if failed else CHECK_SUBSCRIPTIONS_EVERY)
            delay = min(delay * 2, CHECK_SUBSCRIPTIONS_EVERY) if failed else RETRY_FIRST
