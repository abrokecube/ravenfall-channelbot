"""Kick's events as they come from the site: each handled once, old chat not at all.

The site sends an event again after a reconnect if the bot hadn't said it was handled, and Kick
itself can send one twice, so both are caught here.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable

from bot.config import ChannelConfig, Settings
from bot.kick.events import CHAT_EVENT, CHAT_MAX_AGE_S, SOURCE, happened_at
from bot.kick.messages import IncomingMessage, broadcaster_id, parse_chat

logger = logging.getLogger(__name__)

REMEMBERED = 5000
WARN_EVERY_S = 600


@dataclass(frozen=True)
class KickEvent:
    """An event that isn't chat, like a reward redemption."""

    id: str
    kind: str
    version: str
    at: float  # Unix time
    channel_id: str  # the town's own key
    town: str
    payload: dict[str, Any]


MessageListener = Callable[[IncomingMessage], Awaitable[None] | None]
EventListener = Callable[[KickEvent], Awaitable[None] | None]


class _Seen:
    """The last few thousand ids, each with who sent it if that's known. Read from any thread."""

    def __init__(self) -> None:
        self._ids: OrderedDict[str, str] = OrderedDict()

    def __contains__(self, item: str) -> bool:
        return item in self._ids

    def sender(self, item: str) -> str:
        return self._ids.get(item, "")

    def add(self, item: str, sender: str = "") -> None:
        self._ids[item] = sender
        while len(self._ids) > REMEMBERED:
            self._ids.popitem(last=False)


class KickReceiver:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._towns: dict[str, ChannelConfig] = {}  # by Kick user id
        self._message_listeners: list[MessageListener] = []
        self._event_listeners: dict[str, list[EventListener]] = {}
        self._seen = _Seen()  # events
        self._seen_messages = _Seen()  # two subscriptions give one message two event ids
        self._own_messages = _Seen()
        # Who Kick says posted the bot's messages. Once known this counts, not the setting
        self.own_kick_id = settings.kick_bot_user_id or ""
        self.own_name = ""
        # Whether the bot is having this text posted in that town right now
        self.is_posting: Callable[[str, str], bool] = lambda _channel_id, _text: False
        self.on_heard: Callable[[str], None] = lambda _channel_id: None  # chat came from this town
        self._handling: dict[str, asyncio.Task[bool]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._warned: dict[str, float] = {}

    def set_towns(self, channels: list[ChannelConfig]) -> None:
        self._towns = {x.kick_user_id: x for x in channels}

    def add_listener(self, listener: MessageListener) -> Callable[[], None]:
        """Calls `listener(message)` on the main loop for each chat message. Returns the removal."""
        self._message_listeners.append(listener)
        return lambda: self._message_listeners.remove(listener) if listener in self._message_listeners else None

    def add_event_listener(self, kind: str, listener: EventListener) -> Callable[[], None]:
        """Calls `listener(event)` on the main loop for each event of a kind other than chat.

        One that raises gets the event again after the next reconnect to the site.
        """
        listeners = self._event_listeners.setdefault(kind, [])
        listeners.append(listener)
        return lambda: listeners.remove(listener) if listener in listeners else None

    def sent(self, message_id: str) -> None:
        """A message the bot posted, so it knows it as its own also without KICK_BOT_USER_ID."""
        self._own_messages.add(message_id)
        if sender := self._seen_messages.sender(message_id):  # it came back before Kick's answer did
            self._note_own_account(sender)

    def has_seen(self, message_id: str) -> bool:
        """Whether this is the id of a message that came from Kick's chat. From any thread."""
        return message_id in self._seen_messages

    def _note_own_account(self, kick_id: str) -> None:
        """Kick posts the bot's messages from an account of the app's, which isn't the one it logs in with."""
        if kick_id == self.own_kick_id:
            return
        configured, self.own_kick_id = self.settings.kick_bot_user_id, kick_id
        logger.warning(
            f"The bot's messages come from the Kick user {kick_id}, but KICK_BOT_USER_ID "
            f"{f'is {configured}' if configured else 'is not set'}. Put KICK_BOT_USER_ID={kick_id} in .env. "
            "Until then the bot only knows this account as its own while it runs"
        )

    async def handle(self, line: dict[str, Any]) -> bool:
        """An event line from the site (`bot/sitepush.py`). True once it needn't be sent again."""
        event_id, kind, at, payload = line.get("id"), line.get("kind"), line.get("at"), line.get("payload")
        if (
            line.get("source") != SOURCE or not isinstance(event_id, str) or not isinstance(kind, str)
            or not isinstance(at, (int, float)) or not isinstance(payload, dict)
        ):
            logger.warning("The site sent an event the bot doesn't understand")
            return True
        if event_id in self._seen:
            return True
        town = self._towns.get(broadcaster_id(payload))
        if town is None:
            self._warn(f"Ignoring {kind} from a Kick channel that isn't a town's: {broadcaster_id(payload)}")
            return True
        if kind == CHAT_EVENT:
            self._seen.add(event_id)
            self._chat(town, at, payload)
            return True
        # The site may send it again while the first is still being handled
        task = self._handling.get(event_id)
        if task is None:
            event = KickEvent(event_id, kind, str(line.get("version") or ""), at, town.channel_id,
                              town.channel_name.lower(), payload)
            task = self._handling[event_id] = asyncio.create_task(self._event(event), name=f"kick-event-{kind}")
            task.add_done_callback(lambda _t: self._handling.pop(event_id, None))
        return await asyncio.shield(task)

    def _warn(self, text: str) -> None:
        """Logs a warning, the same one at most every ten minutes."""
        now = time.monotonic()
        if now - self._warned.get(text, float("-inf")) >= WARN_EVERY_S:
            if len(self._warned) > 100:
                self._warned.clear()
            self._warned[text] = now
            logger.warning(text)

    def _chat(self, town: ChannelConfig, at: float, payload: dict[str, Any]) -> None:
        message = parse_chat(
            payload, channel_id=town.channel_id, town=town.channel_name.lower(),
            bot_user_id=self.own_kick_id, ravenbot_username=self.settings.kick_ravenbot_username,
            ravenbot_user_id=self.settings.kick_ravenbot_user_id, received_at=at,
        )
        if message is None:
            self._warn("Kick sent a chat message without a sender or an id")
            return
        if message.message_id in self._seen_messages:
            return
        sender = message.sender_id.id
        self._seen_messages.add(message.message_id, sender)
        self.on_heard(message.channel_id)
        age = time.time() - happened_at(CHAT_EVENT, at, payload)
        if age > CHAT_MAX_AGE_S:
            self._warn(f"Dropping chat from {message.town} that came more than {CHAT_MAX_AGE_S:.0f} s late. "
                       "If this goes on, check this computer's clock")
            return
        if message.message_id in self._own_messages:
            self._note_own_account(sender)
            message = replace(message, is_own=True)
        elif not message.is_own and self.is_posting(message.channel_id, message.raw_text):
            message = replace(message, is_own=True)  # before Kick's answer, which says the id
        if message.is_own:
            self.own_name = message.display_name
        flags = f" (the bot, {sender})" if message.is_own else " (RavenBot)" if message.is_ravenbot else ""
        logger.log(
            logging.DEBUG if self._message_listeners else logging.INFO,
            f"[{message.town}] {message.display_name}{flags}: {message.text}",
        )
        for listener in list(self._message_listeners):
            # Each on its own, so a slow command doesn't hold up the next message
            task = asyncio.create_task(self._tell(listener, message), name="kick-message")
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _tell(listener: MessageListener, message: IncomingMessage) -> None:
        try:
            result = listener(message)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception(f"Handling a Kick message in {message.town} failed")

    async def _event(self, event: KickEvent) -> bool:
        listeners = list(self._event_listeners.get(event.kind, ()))
        if not listeners:
            logger.warning(f"[{event.town}] nothing handles Kick's {event.kind} (event {event.id})")
        for listener in listeners:
            try:
                result = listener(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception(f"Handling Kick's {event.kind} in {event.town} failed (event {event.id})")
                return False
        self._seen.add(event.id)
        return True

    async def stop(self) -> None:
        tasks = [*self._tasks, *self._handling.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
