"""Command bans: who may not use which of the bot's commands, in every town.

One list for every `!` and `?` command, saved in the `command_bans` table and kept in
memory. `CommandDispatcher` checks it before each command; code that runs a command's
work some other way (a Twitch reply to an `!ask` answer, a yes/no tower vote) asks
`CommandBans.is_banned` itself. `bot/cogs/command_bans.py` has the chat commands.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Iterable

from twitchAPI.helper import first

from bot.config import get_settings
from database.models import CommandBan as CommandBanRow
from database.session import get_async_session
from database.utils import delete_command_bans, load_command_bans, move_old_command_bans
from .exceptions import CommandError

if TYPE_CHECKING:
    from .global_context import GlobalContext

logger = logging.getLogger(__name__)

# The target of a ban from every command. Not a name a command can have.
ALL_COMMANDS = "*"


def utcnow() -> datetime:
    """Now, as the naive UTC the table holds."""
    return datetime.now(UTC).replace(tzinfo=None)


@dataclass(frozen=True)
class CommandBan:
    """One user's ban from one command and its subcommands (`target`), or from all of them."""
    id: int
    login: str  # lowercase login at ban time
    user_id: str | None
    target: str  # a command's own name in lowercase, never an alias, or ALL_COMMANDS
    reason: str | None = None
    added_by: str | None = None
    added_at: datetime | None = None
    expires_at: datetime | None = None  # naive UTC

    def active(self, now: datetime) -> bool:
        return self.expires_at is None or self.expires_at > now

    def covers(self, command: str) -> bool:
        """Whether this bans `command`: itself, a command it is a subcommand of, or everything."""
        return self.target in (ALL_COMMANDS, command) or command.startswith(self.target + " ")

    def is_for(self, login: str, user_id: str | int | None) -> bool:
        """Whether this user is the banned one: by Twitch id, or by login when an id is missing."""
        if self.user_id is not None and user_id is not None:
            return self.user_id == str(user_id)
        return bool(login) and self.login == login.lower()


def _from_row(row: CommandBanRow) -> CommandBan:
    return CommandBan(
        id=row.id, login=row.login, user_id=row.user_id, target=row.target, reason=row.reason,
        added_by=row.added_by, added_at=row.added_at, expires_at=row.expires_at,
    )


class CommandBans:
    """The ban list. Reads are from memory; the list is replaced whole, so any thread may read it."""

    def __init__(self, session_factory=None):
        self._session_factory = session_factory
        self._bans: tuple[CommandBan, ...] = ()
        self._lock = threading.Lock()  # commands run on several threads' loops

    def _session(self):
        return (self._session_factory or get_async_session)()

    async def load(self) -> None:
        """Load the saved bans, first moving in those of the old `!control` and `!ask` lists."""
        now = utcnow()
        async with self._session() as session:
            moved = await move_old_command_bans(session)
            bans = [_from_row(row) for row in await load_command_bans(session)]
            await delete_command_bans(session, [b.id for b in bans if not b.active(now)])
        if moved:
            logger.info(f"Moved {moved} !control and !ask bans to the command ban list")
        with self._lock:
            self._bans = tuple(b for b in bans if b.active(now))

    def active(self) -> list[CommandBan]:
        """Every ban in force, by login and then command."""
        now = utcnow()
        return sorted((b for b in self._bans if b.active(now)), key=lambda b: (b.login, b.target))

    def find(self, login: str, user_id: str | int | None, command: str) -> CommandBan | None:
        """The ban that keeps this user from `command` (its own name, not an alias), or None."""
        command = command.lower()
        now = utcnow()
        found = [b for b in self._bans if b.covers(command) and b.is_for(login, user_id) and b.active(now)]
        # The one that lasts longest, so the reply doesn't promise an earlier end
        return max(found, key=lambda b: b.expires_at or datetime.max, default=None)

    def is_banned(self, login: str, user_id: str | int | None, command: str) -> bool:
        return self.find(login, user_id, command) is not None

    def of_user(self, login: str, user_id: str | None) -> list[CommandBan]:
        """A user's bans. When their id has none, those saved under `login`: a name since given up."""
        bans = self.active()
        return (
            [b for b in bans if b.is_for(login, user_id)]
            or [b for b in bans if b.login == login.lower()]
        )

    def logins_banned_from(self, command: str) -> list[str]:
        return sorted({b.login for b in self.active() if b.covers(command)})

    async def ban(
        self, login: str, user_id: str | None, targets: Iterable[str], *, added_by: str | None = None,
        reason: str | None = None, expires_at: datetime | None = None,
    ) -> None:
        """Ban a user from each of `targets`, replacing the bans they have from those.

        Raises:
            CommandError: The user is the bot or its owner.
        """
        login = login.lower()
        if _is_protected(login, user_id):
            raise CommandError(f"{login} can't be banned.")
        if user_id is None:
            # Twitch didn't answer: keep the id an earlier ban found
            user_id = next((b.user_id for b in self._bans if b.login == login and b.user_id), None)
        targets = set(targets)
        old = {b.id for b in self._bans if b.target in targets and b.is_for(login, user_id)}
        rows = [
            CommandBanRow(
                login=login, user_id=user_id, target=target, reason=reason, added_by=added_by,
                added_at=utcnow(), expires_at=expires_at,
            )
            for target in sorted(targets)
        ]
        async with self._session() as session:
            await delete_command_bans(session, old)
            session.add_all(rows)
            await session.flush()
            new = tuple(_from_row(row) for row in rows)
        with self._lock:
            self._bans = tuple(b for b in self._bans if b.id not in old) + new
        logger.info(f"{added_by} banned {login} (id {user_id}) from {sorted(targets)} until {expires_at}: {reason}")

    async def unban(
        self, login: str, user_id: str | None, targets: Iterable[str] | None = None, *, by: str | None = None,
    ) -> list[CommandBan]:
        """Lift a user's bans from `targets`, or all of them when None. Returns the lifted bans."""
        wanted = None if targets is None else set(targets)
        lifted = [b for b in self.of_user(login, user_id) if wanted is None or b.target in wanted]
        if not lifted:
            return []
        ids = {b.id for b in lifted}
        async with self._session() as session:
            await delete_command_bans(session, ids)
        with self._lock:
            self._bans = tuple(b for b in self._bans if b.id not in ids)
        logger.info(f"{by} lifted the bans of {login} (id {user_id}) from {[b.target for b in lifted]}")
        return lifted


def _is_protected(login: str, user_id: str | None) -> bool:
    """Whether this is the bot's or its owner's account."""
    settings = get_settings()
    if user_id is not None and str(user_id) in (str(settings.bot_user_id), str(settings.owner_twitch_id)):
        return True
    return login == (settings.owner_twitch_username or "").lower()


async def lookup_twitch_id(g_ctx: GlobalContext, login: str) -> str | None:
    """The Twitch user id of `login`, or None when there's no such user or Twitch can't say."""
    if g_ctx.bot_twitch is None:
        logger.info(f"Not looking up the Twitch id of {login}: Twitch isn't connected")
        return None
    try:
        user = await first(g_ctx.bot_twitch.get_users(logins=[login]))
    except Exception:
        logger.warning(f"Could not look up the Twitch id of {login}", exc_info=True)
        return None
    return str(user.id) if user is not None else None
