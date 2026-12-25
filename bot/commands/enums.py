from __future__ import annotations
from enum import IntEnum, IntFlag, auto, StrEnum, Enum
from typing import Sequence

class EventCategory(IntEnum):
    Generic = auto()
    Message = auto()
    Command = auto()
    RavenBotMessage = auto()
    RavenfallMessage = auto()

class EventSource(IntEnum):
    Unknown = auto()
    Twitch = auto()
    RavenBot = auto()
    Ravenfall = auto()
    HTTPRequest = auto()
    Kick = auto()

class Dispatcher(IntEnum):
    Base = auto()
    Generic = auto()
    Command = auto()
    TwitchRedeem = auto()
    HelperCommand = auto()


class Prefixes(IntFlag):
    """The chat prefixes a command answers on.

    `Command` is the bot's own prefix (`BOT_COMMAND_PREFIX`, default `!`) and
    `Helper` is the merged helper bot's (`HELPER_COMMAND_PREFIX`, default `?`).
    A command registered on both runs once per message: a message starts with
    one prefix, so only one dispatcher claims it.
    """

    COMMAND = 1
    HELPER = 2
    BOTH = COMMAND | HELPER


def prefixes_to_dispatchers(
    value: Prefixes | Dispatcher | Sequence[Prefixes | Dispatcher],
) -> list[Dispatcher]:
    """Normalize a `prefixes=`/`default_dispatchers` argument to dispatcher ids."""
    if isinstance(value, (list, tuple, set, frozenset)):
        out: list[Dispatcher] = []
        for item in value:
            for dispatcher in prefixes_to_dispatchers(item):
                if dispatcher not in out:
                    out.append(dispatcher)
        return out
    if isinstance(value, Dispatcher):
        return [value]
    flags = Prefixes(value)
    out = []
    if flags & Prefixes.COMMAND:
        out.append(Dispatcher.Command)
    if flags & Prefixes.HELPER:
        out.append(Dispatcher.HelperCommand)
    return out

# The command dispatchers in display order. Help listings show every command
# with the prefixes it answers on, so this order is what a "both" command lists.
COMMAND_DISPATCHER_ORDER: tuple[Dispatcher, ...] = (
    Dispatcher.Command,
    Dispatcher.HelperCommand,
)

class BucketType(IntEnum):
    USER = auto()
    CHANNEL = auto()
    GUILD = auto()
    GLOBAL = auto()

class ParameterKind(IntEnum):
    POSITIONAL_ONLY = auto()
    POSITIONAL_OR_KEYWORD = auto()
    VAR_POSITIONAL = auto()
    KEYWORD_ONLY = auto()
    VAR_KEYWORD = auto()

class UserRole(StrEnum):
    BOT_ADMINISTRATOR = 'bot_admin'
    ADMINISTRATOR = 'admin'
    MODERATOR = 'moderator'
    USER = 'user'
    
    def level(self) -> int:
        return USER_ROLE_HIERARCHY_VALUES.get(self, 0)

USER_ROLE_HIERARCHY = (
    UserRole.BOT_ADMINISTRATOR,
    UserRole.ADMINISTRATOR,
    UserRole.MODERATOR,
    UserRole.USER
)
USER_ROLE_HIERARCHY_VALUES: dict[UserRole, int] = {}
for i, u in enumerate(reversed(USER_ROLE_HIERARCHY)):
    if isinstance(u, tuple):
        for su in u:
            USER_ROLE_HIERARCHY_VALUES[su] = i
    else:
        USER_ROLE_HIERARCHY_VALUES[u] = i

class TwitchCustomRewardRedemptionStatus(Enum):
    UNFULFILLED = 'UNFULFILLED'
    FULFILLED = 'FULFILLED'
    CANCELED = 'CANCELED'
