"""Kick's webhook events, as the site passes them to the bot. Shared by both processes."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

SOURCE = "kick"
CHAT_EVENT = "chat.message.sent"
CHAT_VERSION = 1
REDEMPTION_EVENT = "channel.reward.redemption.updated"
REDEMPTION_VERSION = 1

# A command that comes later than this would surprise everyone, so old chat is dropped
CHAT_MAX_AGE_S = 60.0
# Everything else (reward redemptions) somebody paid for: late is better than never
EVENT_MAX_AGE_S = 24 * 3600.0


def max_age(kind: str) -> float:
    return CHAT_MAX_AGE_S if kind == CHAT_EVENT else EVENT_MAX_AGE_S


def parse_time(text: Any) -> float | None:
    """An RFC 3339 time as a Unix time, None if it isn't one."""
    if not isinstance(text, str) or len(text) > 64:
        return None
    try:
        when = datetime.fromisoformat(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def happened_at(kind: str, delivered_at: float, payload: dict[str, Any]) -> float:
    """When the event happened. Kick may stamp a retry with a new time, so chat goes by its own."""
    if kind == CHAT_EVENT:
        created = parse_time(payload.get("created_at"))
        if created is not None:
            return min(created, delivered_at)
    return delivered_at
