"""Core types of the game command translation layer.

`translate()` in `bot.gamecommands.core` turns a chat line such as
"!train fishing 90" into a `GameCommand`, the identifier and JSON content of
the message RavenBot would have sent to the game for it. It never talks to
Twitch, the middleman or the game, and it never decides who the message is
from: the `!control` cog that calls it builds the sender (with
`bot/gameio.py: get_sender_str(safe=True)`) and does the sending.

The allowlist lives in `bot/gamecommands/table.py`, one entry per RavenBot
command. Every entry carries an explicit state - `ALLOWED`, `DENIED` or
`UNDECIDED` - and commands whose forms differ carry a `forms` mapping of
"form -> state", so one line flips one form (for example `!tower all` alone).
`UNDECIDED` entries are denied for now, grouped so the streamer can allow them
later in one place.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

# Allowlist states. UNDECIDED entries behave like DENIED until the streamer
# flips them; they only differ in the table, so a refusal message can say
# "not allowed" instead of "unknown command".
ALLOWED = "allowed"
DENIED = "denied"
UNDECIDED = "undecided"

# The empty GUIDs and default flags of a User built from a name alone, the way
# RavenBot's UserProvider.Get(username) -> CreateUser does (UserProvider.cs).
# The game finds such a player by name (PlayerManager.GetPlayer -> GetPlayerByName).
NO_ID = "00000000-0000-0000-0000-000000000000"


class CommandRefused(Exception):
    """The chat text was not translated; `str(e)` is shown to the chatter.

    Keep the message short: it is posted in Twitch chat.
    """


@dataclass(frozen=True)
class GameCommand:
    """A message for the game, as RavenBot would build it.

    `content` becomes the message's Content through `json.dumps`, exactly like
    `RavenBotMessageBuilder` (bot/message_builders.py). It matches what the
    game's handler for `identifier` deserializes:

    - ``{}``          where RavenBot sends `Empty` and the game ignores content
    - ``None``        where RavenBot sends a null string or int argument
    - a `str`         for the game's `ChatBotCommandHandler<string>` handlers
    - an `int`/`float` for `ttt_play` and `set_player_scale`
    - a `dict`        for request objects (`task`, `duel`) with the C# property
      names as keys ("Task"/"Arguments", the User fields)
    """

    identifier: str
    content: Any
    # Send the message as this player instead of the controlled character.
    # RavenBot does this for !inspect <player>, whose target goes in the
    # message's Sender (InspectCommandProcessor.cs). The caller builds that
    # sender, with get_sender_str(..., safe=True) like any other.
    sender_name: str | None = None


@dataclass
class TranslateContext:
    """Everything the translation needs to know about the town, injectable for tests.

    Attributes:
        owner_characters: lowercase logins of the streamer's characters.
            `!gift` and `!send` recipients must be in here.
        players_in_town: lowercase logins present in the town. When it is not
            empty, player targets (duels) are refused unless they are in it;
            the game checks presence itself, this only answers sooner.
        find_user: optional lookup returning the game `User` dict for a target
            name (as the sender dicts in `database/utils.py`), so the game can
            match a duel target by platform id rather than by name. When it
            returns None, a minimal name-only User is built instead, which is
            what RavenBot itself sends for a name it has not seen.
    """

    owner_characters: set[str] = field(default_factory=set)
    players_in_town: set[str] = field(default_factory=set)
    find_user: Callable[[str], dict[str, Any] | None] | None = None


def minimal_user(name: str) -> dict[str, Any]:
    """A game User dict for `name` with nothing but the name filled in.

    Mirrors RavenBot's `User(Guid.Empty, Guid.Empty, username, username, null,
    null, null, false, ..., "1")` (RavenBot.Core/Models/User.cs): the game
    finds the player by name when Id and PlatformId are empty.
    """
    return {
        "Id": NO_ID,
        "CharacterId": NO_ID,
        "Platform": None,
        "PlatformId": None,
        "Username": name,
        "DisplayName": name,
        "Color": None,
        "IsBroadcaster": False,
        "IsModerator": False,
        "IsSubscriber": False,
        "IsVip": False,
        "IsGameAdministrator": False,
        "IsGameModerator": False,
        "SubTier": 0,
        "Identifier": "1",
    }


@dataclass(frozen=True)
class CommandSpec:
    """One RavenBot command in the allowlist table (`bot/gamecommands/table.py`).

    Attributes:
        aliases: the command's names in RavenBot, lowercase and without "!".
            The first is the canonical one used in notes and refusal messages.
        state: ALLOWED, DENIED or UNDECIDED for the whole command.
        identifier: the game message identifier the command (mainly) sends;
            None for chat-only commands and families that send several.
        handler: builds the GameCommand for allowed commands. None when the
            command is refused outright, or the handler refuses per form.
        forms: "form -> state" for commands whose forms are allowed differently
            ("": the bare form, a subcommand word, or "<arg>": with arguments).
            Handlers consult this so each form flips in one place.
        note: why a denied command is denied, or what an undecided one needs.
    """

    aliases: tuple[str, ...]
    state: str
    identifier: str | None = None
    handler: Callable[[str, list[str], TranslateContext], GameCommand] | None = None
    forms: Mapping[str, str] | None = None
    note: str = ""
