"""A Twitch chat for tests of a town the bot is in (`RFChannel.has_chat`)."""

from types import SimpleNamespace
from unittest import mock


def ready_chat() -> SimpleNamespace:
    """A chat that is connected and in every room."""
    return SimpleNamespace(
        is_ready=True,
        is_connected=lambda: True,
        is_in_room=lambda _name: True,
        send_message=mock.AsyncMock(),
        twitch=mock.AsyncMock(),
    )


def chat_manager(**values) -> SimpleNamespace:
    """Just enough of `RFChannelManager` for a town with chat."""
    return SimpleNamespace(**{"chat": ready_chat(), "twitches": {}, **values})
