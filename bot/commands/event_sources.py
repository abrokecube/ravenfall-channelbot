from __future__ import annotations
import asyncio
import logging
import time
from typing import TYPE_CHECKING, Callable, Awaitable, Dict, Sequence, Set
if TYPE_CHECKING:
    from .event_manager import EventManager

from bot.config import KICK
from bot.identity import KickId, is_owner

from .enums import EventCategory, EventSource, UserRole
from .events import BaseEvent, KickMessageEvent, MessageEvent, TwitchMessageEvent, TwitchRedemptionEvent
from .middlewares import filter_text

LOGGER = logging.getLogger(__name__)
    
class BaseEventSource:
    def __init__(self):
        # self.event_manager: EventManager = None
        self.event_platform: EventSource = EventSource.Unknown
        self.event_processor_callback: Callable[[BaseEvent], None | Awaitable[None]] | None = None
        
    async def send_event(self, event: BaseEvent):
        if self.event_processor_callback:
            await self.event_processor_callback(event)

if TYPE_CHECKING:
    from twitchAPI.twitch import Twitch, TwitchUser
    from twitchAPI.chat import Chat, ChatMessage, ChatUser
    from twitchAPI.type import ChatEvent
    from twitchAPI.object.eventsub import ChannelPointsCustomRewardRedemptionData
    from bot.identity import Identities
    from bot.kick.connection import KickConnection
    from bot.kick.messages import IncomingMessage

class TwitchAPIEventSource(BaseEventSource):
    def __init__(
        self, chat: Chat, bot_twitch: Twitch,
        channel_twitches: Dict[str, Twitch],
        bot_user: TwitchUser, bot_admin_uids: Set[str]):
        super().__init__()
        self.event_platform = EventSource.Twitch
        self.chat: Chat = chat
        self.bot_twitch: Twitch = bot_twitch
        self.bot_user: TwitchUser = bot_user
        self.channel_twitches: Dict[str, Twitch] = channel_twitches
        self.bot_admin_uids = bot_admin_uids
    
    def register_events(self, chat: Chat):
        chat.register_event(ChatEvent.MESSAGE, self.on_message)
    
    def _get_user_roles(self, user: ChatUser, room_id: str):
        roles = set()
        if user.id in self.bot_admin_uids:
            roles.add(UserRole.BOT_ADMINISTRATOR)
        if user.id == room_id:
            roles.add(UserRole.ADMINISTRATOR)
        if user.lead_mod:
            roles.add(UserRole.ADMINISTRATOR)
        if user.mod:
            roles.add(UserRole.MODERATOR)
        roles.add(UserRole.USER)
        return roles
    
    async def on_message(self, message: ChatMessage):
        await self.send_event(TwitchMessageEvent(
            data=message,
            text=message.text,
            id=message.id,
            author_login=message.user.name,
            author_name=message.user.display_name,
            author_id=message.user.id,
            author_roles=self._get_user_roles(message.user, message.room.room_id),
            room_name=message.room.name,
            room_id=message.room.room_id,
            bot_user_id=self.bot_user.id,
            bot_user_login=self.bot_user.login,
            bot_user_name=self.bot_user.display_name,
            bot_twitch=self.bot_twitch,
            channel_twitch=self.channel_twitches.get(message.room.room_id),
            twitch_chat=message.chat
        ))

    async def on_channel_point_redemption(self, redemption: ChannelPointsCustomRewardRedemptionData):
        await self.send_event(TwitchRedemptionEvent(
            data=redemption,
            text=redemption.user_input,
            id=redemption.id,
            author_login=redemption.user_login,
            author_name=redemption.user_name,
            author_id=redemption.user_id,
            author_roles=set([UserRole.USER]),
            room_name=redemption.broadcaster_user_login,
            room_id=redemption.broadcaster_user_id,
            bot_user_id=self.bot_user.id,
            bot_user_login=self.bot_user.login,
            bot_user_name=self.bot_user.display_name,
            bot_twitch=self.bot_twitch,
            channel_twitch=self.channel_twitches.get(redemption.broadcaster_user_id),
            twitch_chat=self.chat,
            redeem_name=redemption.reward.title,
            redeem_id=redemption.reward.id,
            redeem_cost=redemption.reward.cost
        ))


class KickEventSource(BaseEventSource):
    """The towns' Kick chat, for the commands and the `on_message` listeners.

    `on_message` is a listener of the `KickConnection`'s, which calls it in a task of its own for
    each message. Every chatter's messages reach the event manager in the order they were sent.
    Then they are handled side by side, as Twitch's are.
    """

    def __init__(self, kick: KickConnection, identities: Identities, prefixes: Callable[[], Sequence[str]]):
        """`prefixes` gives those of the commands (`EventManager.command_prefixes`)."""
        super().__init__()
        self.event_platform = EventSource.Kick
        self.kick = kick
        self.identities = identities
        self.prefixes = prefixes
        self._started_at = time.time()
        self._turns: dict[str, tuple[asyncio.Lock, int]] = {}  # by Kick id: whose turn it is, and how many wait

    def _get_user_roles(self, message: IncomingMessage) -> set[UserRole]:
        """By id and what Kick says about the sender. A name proves nothing."""
        roles = {UserRole.USER}
        if is_owner(KICK, message.sender_id.id) or message.is_own:
            roles.add(UserRole.BOT_ADMINISTRATOR)
        if message.is_broadcaster:
            roles.add(UserRole.ADMINISTRATOR)
        if message.is_moderator:
            roles.add(UserRole.MODERATOR)
        return roles

    async def _user_id(self, message: IncomingMessage, kick_id: KickId, asks: bool) -> str:
        """The bot's own id for the sender. RavenNest is only asked for somebody whose message `asks`
        for something; the others are who they were."""
        known = self.identities.known(kick_id)
        if message.is_own or message.is_ravenbot:
            return str(known.user_id if known is not None else kick_id.own_user_id)
        if known is not None and known.login == message.username and not asks:
            return str(known.user_id)
        found = await self.identities.resolve(
            kick_id, login=message.username, display_name=message.display_name, color=message.color,
        )
        return str(found.user_id)

    def _bot_user_id(self) -> str:
        kick_id = KickId.try_parse(self.kick.bot_kick_id)
        if kick_id is None:
            return ""
        known = self.identities.known(kick_id)
        return str(known.user_id if known is not None else kick_id.own_user_id)

    async def on_message(self, message: IncomingMessage) -> None:
        kick_id = KickId.try_parse(message.sender_id.id)
        if kick_id is None:
            LOGGER.warning(f"Ignoring a Kick message in {message.town} from {message.sender_id}, which isn't a user")
            return
        is_command = filter_text(message.text).startswith(tuple(self.prefixes()))
        from_a_bot = message.is_own or message.is_ravenbot
        if is_command and from_a_bot:
            return  # some listeners take commands too
        if is_command and message.sent_at.timestamp() < self._started_at:
            # The bot may have run it before it restarted
            LOGGER.info(f"Not running a Kick command in {message.town} from before the bot started")
            return
        lock, waiting = self._turns.get(message.sender_id.id, (None, 0))
        lock = lock or asyncio.Lock()
        self._turns[message.sender_id.id] = (lock, waiting + 1)
        try:
            async with lock:
                try:
                    user_id = await self._user_id(message, kick_id, is_command)
                except Exception:
                    # Nobody else's credits, and no ban slipped past
                    LOGGER.exception(f"Dropping a Kick message in {message.town}: can't tell who {message.sender_id} is")
                    return
                handling = asyncio.create_task(self.send_event(self._event(message, user_id, from_a_bot)))
        finally:
            _, waiting = self._turns[message.sender_id.id]
            if waiting > 1:
                self._turns[message.sender_id.id] = (lock, waiting - 1)
            else:
                del self._turns[message.sender_id.id]
        await handling

    def _event(self, message: IncomingMessage, user_id: str, from_a_bot: bool) -> KickMessageEvent:
        bot_name = self.kick.bot_name
        event = KickMessageEvent(
            data=message,
            text=message.text,
            id=message.message_id,
            author_login=message.username,
            author_name=message.display_name,
            author_id=user_id,
            author_roles=self._get_user_roles(message),
            room_name=message.town,
            room_id=message.channel_id,
            bot_user_id=self._bot_user_id(),
            bot_user_login=bot_name.lower(),
            bot_user_name=bot_name,
            kick=self.kick,
        )
        if from_a_bot:
            # Only for listeners like the chat log: the command dispatchers take `Message` events
            event.categories = (EventCategory.Generic,)
        return event
