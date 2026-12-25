from __future__ import annotations
from typing import List, Dict, Any, TYPE_CHECKING, Set, Tuple
from dataclasses import dataclass, field
import asyncio
import logging

LOGGER = logging.getLogger(__name__)

# How long a command waits for its message to be posted on Kick, which takes one per 1.1 s and
# can be down. The message goes out all the same, in order, but whatever the command holds (credits,
# the town's gifts) isn't held up by it.
KICK_SEND_WAIT = 5.0
_kick_sends: set[asyncio.Future] = set()

from .enums import BucketType, EventCategory, EventSource, UserRole, TwitchCustomRewardRedemptionStatus
from .exceptions import CommandError
from .modals import ChatRoomCapabilities
from twitchAPI.type import TwitchResourceNotFound
from utils.strutils import split_by_utf16_bytes

@dataclass(kw_only=True)
class BaseEvent:
    categories: Tuple[EventCategory]
    platform: EventSource = EventSource.Unknown
    data: Dict

@dataclass(kw_only=True)
class MessageEvent(BaseEvent):
    categories: List[EventCategory] = (EventCategory.Message, EventCategory.Generic)
    platform: EventSource = EventSource.Unknown
    text: str
    id: str
    author_login: str
    author_name: str
    author_id: str
    author_roles: Set[UserRole]
    room_name: str
    room_id: str
    room_capabilities: ChatRoomCapabilities
    bot_user_login: str
    bot_user_name: str
    bot_user_id: str

    def get_bucket_key(self, bucket: BucketType) -> str:
        if bucket == BucketType.USER:
            return self.author_id
        # Twitch has no guilds, so a room is the closest thing to one.
        if bucket in (BucketType.CHANNEL, BucketType.GUILD):
            return self.room_id
        return "global"

    async def send(self, text: str, **kwargs):
        pass
    
    async def reply(self, text: str, **kwargs):
        pass

def filter_text(context: MessageEvent, text: str, *, max_length: int | None = None):
    if not context.room_capabilities.multiline:
        text = " - ".join(text.splitlines())
    split_text = [text]
    char_limit = max_length or context.room_capabilities.max_message_length
    if char_limit is not None and char_limit > 0:
        split_text = split_by_utf16_bytes(text, char_limit)
    return split_text

if TYPE_CHECKING:
    from .command_parser import CommandArgs

@dataclass(kw_only=True)
class CommandEvent:
    message: MessageEvent
    prefix: str
    invoked_with: str
    parsed_args: CommandArgs
    parameters_text: str
    specified_parameters: set[str] = field(default_factory=set)

    def get_bucket_key(self, bucket: BucketType) -> str:
        return self.message.get_bucket_key(bucket)

if TYPE_CHECKING:
    from twitchAPI.object.eventsub import ChannelPointsCustomRewardRedemptionData
    from twitchAPI.twitch import Twitch
    from twitchAPI.chat import ChatMessage as TwitchChatMessage
    from twitchAPI.chat import Chat as TwitchChat
    from bot.kick.connection import KickConnection
    from bot.kick.messages import IncomingMessage
    from bot.kick.rewards import OpenRedemption
    
@dataclass(kw_only=True)
class TwitchMessageEvent(MessageEvent):
    platform: EventSource = EventSource.Twitch
    bot_twitch: Twitch
    channel_twitch: Twitch
    twitch_chat: TwitchChat
    data: TwitchChatMessage
    room_capabilities: ChatRoomCapabilities = ChatRoomCapabilities(
        multiline=False,
        max_message_length=500
    )

    async def _send_irc(self, text, *, reply_id: str = None):
        await self.twitch_chat.send_message(self.room_name, text, reply_id)
        
    async def _send_http(self, text, *, reply_id: str = None):
        await self.channel_twitch.send_chat_message(
            self.room_id, self.bot_user_id, text, reply_id
        )
    async def _send(self, text: str, *, use_http: bool = True, reply_id: str = None):
        # Only channels with channel point redeems have their own Twitch client
        if self.channel_twitch is None:
            methods = [self._send_irc]
        elif use_http:
            methods = [self._send_http, self._send_irc]
        else:
            methods = [self._send_irc, self._send_http]
        for m in methods:
            try:
                await m(text, reply_id=reply_id)
                break
            except Exception as e:
                LOGGER.warning("Failed to send message", exc_info=True)
                continue

    async def send(self, text: str, *, me: bool = False, use_http: bool = True, reply_id: str = None):
        char_limit = self.room_capabilities.max_message_length
        if me:
            char_limit -= 4
        for text_ in filter_text(self, text, max_length=char_limit):
            if me:
                text_ = f"/me {text_}"
            await self._send(text_, use_http=use_http, reply_id=reply_id)

    async def reply(self, text: str, *, use_http: bool = True):
        char_limit = self.room_capabilities.max_message_length - len(self.author_login) - 2
        for text_ in filter_text(self, text, max_length=char_limit):
            await self._send(text_, use_http=use_http, reply_id=self.id)

@dataclass(kw_only=True)
class KickMessageEvent(MessageEvent):
    """A message in a town's Kick chat.

    `author_id` and `bot_user_id` are the bot's own ids for a user (bot/identity.py: a Twitch id or
    a negative number), never Kick ids; the Kick id is in `data.sender_id`. `room_id` is the town's
    own key (`ChannelConfig.channel_id`) and `room_name` its name, as on Twitch.
    """
    platform: EventSource = EventSource.Kick
    kick: KickConnection
    data: IncomingMessage
    room_capabilities: ChatRoomCapabilities = ChatRoomCapabilities(
        multiline=False,
        max_message_length=500
    )

    async def send(self, text: str, *, me: bool = False, use_http: bool = True, reply_id: str | None = None):
        """Kick has no /me and one way to send: `me` and `use_http` are only there for Twitch."""
        text = " - ".join(text.splitlines())
        if text.lstrip().startswith(("!", "?")):
            # The official RavenBot runs commands from every account, this bot's too
            text = f"· {text.lstrip()}"
        # The connection splits long texts by Kick's own limits, and logs what isn't posted
        sending = asyncio.ensure_future(self.kick.send(self.room_id, text, reply_to=reply_id))
        _kick_sends.add(sending)
        sending.add_done_callback(_kick_sends.discard)
        done, _ = await asyncio.wait({sending}, timeout=KICK_SEND_WAIT)
        if done:
            sending.result()

    async def reply(self, text: str, *, use_http: bool = True):
        await self.send(text, reply_id=self.id)

@dataclass(kw_only=True)
class TwitchRedemptionEvent(TwitchMessageEvent):
    categories: List[EventCategory] = (EventCategory.Generic,)
    data: ChannelPointsCustomRewardRedemptionData
    redeem_name: str
    redeem_id: str
    redeem_cost: str
    
    async def update_status(self, status: TwitchCustomRewardRedemptionStatus):
        if self.channel_twitch is None:
            LOGGER.warning(f"No Twitch login to set a redemption to {status.value} ({self.redeem_name}: {self.redeem_id})")
        elif self.data.status == "unfulfilled":
            try:
                await self.channel_twitch.update_redemption_status(
                    self.data.broadcaster_user_id,
                    self.data.reward.id,
                    self.data.id,
                    status
                )
            except TwitchResourceNotFound:
                LOGGER.warning(f"Redemption resource was already used ({self.redeem_name}: {self.redeem_id})")
        else:
            # logger.warning(f"Redemption is not in the UNFULFILLED state (current: {self.redemption.status})")
            pass
    
    async def fulfill(self):
        await self.update_status(TwitchCustomRewardRedemptionStatus.FULFILLED)
    
    async def cancel(self):
        await self.update_status(TwitchCustomRewardRedemptionStatus.CANCELED)
        
    async def reply(self, text, *, use_http = True):
        return await super().send(f"@{self.author_login} {text}", use_http=use_http)

@dataclass(kw_only=True)
class KickRedemptionEvent(KickMessageEvent):
    """A channel reward redeemed on Kick, for the same listeners as Twitch's.

    `id` is the redemption's, which no message can reply to. `author_id` is the bot's own id for the
    user, as in every `KickMessageEvent`. `redeem_id` is the reward's id, as on Twitch.

    The first of `fulfill`, `cancel`, `leave_open` and `OpenRedemption`'s methods decides, for good:
    it's in the database before they return, and the others do nothing after it. Kick is told later.
    A handler that decides nothing has fulfilled it.
    """
    categories: List[EventCategory] = (EventCategory.Generic,)
    data: OpenRedemption
    redeem_name: str
    redeem_id: str
    redeem_cost: int

    async def send(self, text: str, *, me: bool = False, use_http: bool = True, reply_id: str | None = None):
        """Says something without waiting for Kick to post it, so that chat never holds up a redemption."""
        self.kick.send_soon(self.room_id, " - ".join(text.splitlines()))

    async def fulfill(self) -> bool:
        """Keeps the points. False if something else was decided before."""
        return await self.data.accept()

    async def cancel(self) -> bool:
        """Gives the points back. False if they can't be: see `OpenRedemption.reject`."""
        return await self.data.reject()

    async def leave_open(self, note: str) -> None:
        """Leaves it to a person, because nobody can tell if the user got what they paid for."""
        await self.data.leave_open(note)

    async def failed(self, error: Exception) -> None:
        """Refunds it after a handler raised, unless something was decided before that."""
        refunded = await self.data.reject(f"{type(error).__name__}: {error}")
        if isinstance(error, CommandError):
            text = error.message.rstrip('.')
        else:
            text = "An error occurred"
        await self.send(f"❌ {text}." + (" (Points refunded)" if refunded else ""))

    async def reply(self, text: str, *, use_http: bool = True):
        await self.send(f"@{self.author_login} {text}")
