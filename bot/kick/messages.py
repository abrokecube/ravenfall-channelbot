"""A chat message, the same whatever platform it's from. Only Kick makes them so far."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from bot.config import KICK
from bot.kick.events import parse_time

_EMOTE = re.compile(r"\[emote:\d+:([^\[\]]*)\]")


@dataclass(frozen=True)
class PlatformId:
    """A user's id with the platform it's from: the same number is somebody else on another one.

    It isn't a string and doesn't equal one, so it can't be used as a Twitch id by mistake.
    """

    platform: str
    id: str

    def __str__(self) -> str:
        return f"{self.platform}:{self.id}"


@dataclass(frozen=True)
class RepliedTo:
    message_id: str
    sender_id: PlatformId | None
    username: str
    text: str


@dataclass(frozen=True)
class IncomingMessage:
    platform: str
    message_id: str
    # The town's own key (`ChannelConfig.channel_id`), not an id on this platform
    channel_id: str
    town: str
    sender_id: PlatformId
    username: str  # lowercase
    display_name: str
    color: str  # "#RRGGBB" or ""
    badges: tuple[str, ...]
    is_broadcaster: bool
    is_moderator: bool
    is_vip: bool
    is_subscriber: bool
    text: str  # with emotes as their names
    raw_text: str
    sent_at: datetime  # UTC
    reply: RepliedTo | None = None
    is_own: bool = False  # the bot's own message
    is_ravenbot: bool = False  # the official RavenBot's


def readable(text: str) -> str:
    """The text with `[emote:123:KEKW]` as `KEKW`, a word of its own."""
    out, end = [], 0
    for match in _EMOTE.finditer(text):
        before = text[end:match.start()]
        if before and not before[-1].isspace() or not before and out:
            before += " "
        out += [before, match[1]]
        end = match.end()
    rest = text[end:]
    if out and rest and not rest[0].isspace():
        rest = " " + rest
    return "".join([*out, rest])


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _user_id(user: Any) -> str:
    value = user.get("user_id") if isinstance(user, dict) else None
    return str(value) if isinstance(value, (int, str)) and not isinstance(value, bool) and value else ""


def broadcaster_id(payload: dict[str, Any]) -> str:
    """The Kick user id of the channel an event is from, "" if it doesn't say."""
    return _user_id(payload.get("broadcaster"))


def parse_chat(
    payload: dict[str, Any], *, channel_id: str, town: str, bot_user_id: str | None,
    ravenbot_username: str, ravenbot_user_id: str | None, received_at: float,
) -> IncomingMessage | None:
    """A `chat.message.sent` event's message, None if it doesn't have what one needs."""
    sender = payload.get("sender")
    sender_id, message_id = _user_id(sender), _text(payload.get("message_id"))
    if not isinstance(sender, dict) or not sender_id or not message_id:
        return None
    name = _text(sender.get("username"))
    identity = sender.get("identity") if isinstance(sender.get("identity"), dict) else {}
    raw_badges = identity.get("badges") if isinstance(identity.get("badges"), list) else []
    badges = tuple(_text(x.get("type")).lower() for x in raw_badges if isinstance(x, dict) and x.get("type"))
    raw_text = _text(payload.get("content"))

    reply = None
    parent = payload.get("replies_to")
    if isinstance(parent, dict) and parent.get("message_id"):
        parent_sender = parent.get("sender") if isinstance(parent.get("sender"), dict) else {}
        parent_id = _user_id(parent_sender)
        reply = RepliedTo(
            message_id=_text(parent["message_id"]),
            sender_id=PlatformId(KICK, parent_id) if parent_id else None,
            username=_text(parent_sender.get("username")).lower(),
            text=readable(_text(parent.get("content"))),
        )

    if ravenbot_user_id:
        is_ravenbot = sender_id == ravenbot_user_id
    else:
        # With its @, if it has one: "Ravenfall" can be anybody's name
        is_ravenbot = name.casefold() == ravenbot_username.casefold() != ""
    sent_at = parse_time(payload.get("created_at"))
    return IncomingMessage(
        platform=KICK, message_id=message_id, channel_id=channel_id, town=town,
        sender_id=PlatformId(KICK, sender_id), username=name.lower(), display_name=name,
        color=_text(identity.get("username_color")), badges=badges,
        is_broadcaster=sender_id == broadcaster_id(payload), is_moderator="moderator" in badges,
        is_vip="vip" in badges, is_subscriber="subscriber" in badges,
        text=readable(raw_text), raw_text=raw_text,
        sent_at=datetime.fromtimestamp(received_at if sent_at is None else sent_at, timezone.utc),
        reply=reply, is_own=bool(bot_user_id) and sender_id == bot_user_id, is_ravenbot=is_ravenbot,
    )
