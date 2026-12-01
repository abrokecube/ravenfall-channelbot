"""Chat text to game message: the pure translation layer behind !control.

A later `!control <character> !command args` cog will let Twitch chatters make
the streamer's own Ravenfall characters run game commands: the bot builds the
game message itself and sends it through the middleman, exactly as RavenBot
would, instead of posting chat as those accounts. This package is only the
translation: `translate(text, ctx)` turns one chat line into the
`GameCommand` (identifier + JSON content) RavenBot would have produced, or
raises `CommandRefused` with a short message for the chatter. It sends
nothing, reads no process state, and stays sync and offline.

The allowlist (`bot/gamecommands/table.py`, one entry per RavenBot command)
fails closed: unknown commands are refused, and so is any subcommand the
streamer has not allowed. Each entry carries an explicit ALLOWED / DENIED /
UNDECIDED state, and mixed commands carry a "form -> state" table
(`bot/gamecommands/handlers.py`), so the streamer flips one line to change one
form. UNDECIDED entries are denied for now, grouped to be flipped together.

Typical use:

    from bot.gamecommands import CommandRefused, TranslateContext, translate

    ctx = TranslateContext(owner_characters={"owner", "stock"}, players_in_town={"owner", "bob"})
    try:
        command = translate("!train fishing 90", ctx)
        # -> GameCommand(identifier="task", content={"Task": "Fishing", "Arguments": ["fishing", "90"]})
        # the cog wraps it in RavenBotMessageBuilder with a safe sender and sends it
    except CommandRefused as e:
        ...  # tell the chatter str(e)
"""

from bot.gamecommands.base import (
    ALLOWED,
    DENIED,
    UNDECIDED,
    CommandRefused,
    CommandSpec,
    GameCommand,
    TranslateContext,
    minimal_user,
)
from bot.gamecommands.core import REGISTRY, describe_registry, translate

__all__ = [
    "ALLOWED",
    "DENIED",
    "UNDECIDED",
    "CommandRefused",
    "CommandSpec",
    "GameCommand",
    "REGISTRY",
    "TranslateContext",
    "describe_registry",
    "minimal_user",
    "translate",
]
