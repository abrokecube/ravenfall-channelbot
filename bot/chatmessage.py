"""A chat message as a town handles it, the same whether it's from Twitch or Kick.

For what `RFChannel` does with chat itself: the commands it answers beside RavenBot, and RavenBot's
own messages. The command framework has its own events (bot/commands/events.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Awaitable, Callable

from .config import KICK, TWITCH, get_settings

if TYPE_CHECKING:
    from twitchAPI.chat import ChatMessage

    from .kick.messages import IncomingMessage


@dataclass(frozen=True)
class TownMessage:
    platform: str  # TWITCH or KICK
    id: str  # what a reply names. RavenBot uses it as the CorrelationId of the command in it
    text: str
    # The chatter on `platform`. On Kick the login isn't their name in the game: that has to go
    # by who they are (bot/chatplayer.py)
    platform_id: str
    login: str
    display_name: str
    is_broadcaster: bool = False
    is_moderator: bool = False
    is_vip: bool = False
    is_first: bool = False  # their first message in the channel ever. Kick doesn't say
    is_bot: bool = False  # this bot's own message
    is_ravenbot: bool = False
    # Twitch's own way to reply to it. None: `RFChannel.send_chat_message` with the id
    respond: Callable[[str], Awaitable[None]] | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_twitch(cls, message: ChatMessage, channel_id: str) -> TownMessage:
        user, settings = message.user, get_settings()
        badges = getattr(user, "badges", None) or {}
        return cls(
            platform=TWITCH, id=message.id, text=message.text, platform_id=user.id, login=user.name,
            display_name=getattr(user, "display_name", None) or user.name,
            is_broadcaster="broadcaster" in badges or str(user.id) == str(channel_id),
            is_moderator=bool(getattr(user, "mod", False)),
            is_vip=bool(getattr(user, "vip", False)) or "vip" in badges,
            is_first=message.first,
            is_bot=user.id == settings.bot_user_id, is_ravenbot=user.id == settings.ravenbot_user_id,
            respond=getattr(message, "reply", None),
        )

    @classmethod
    def from_kick(cls, message: IncomingMessage) -> TownMessage:
        return cls(
            platform=KICK, id=message.message_id, text=message.text, platform_id=message.sender_id.id,
            login=message.username, display_name=message.display_name, is_broadcaster=message.is_broadcaster,
            is_moderator=message.is_moderator, is_vip=message.is_vip, is_bot=message.is_own,
            is_ravenbot=message.is_ravenbot,
        )
