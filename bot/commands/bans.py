"""Command bans: who may not use which of the bot's commands, in every town.

One list for every `!` and `?` command, saved in the `command_bans` table and kept in
memory. `CommandDispatcher` checks it before each command; code that runs a command's
work some other way (a Twitch reply to an `!ask` answer, a yes/no tower vote) asks
`CommandBans.is_banned` itself. `bot/cogs/command_bans.py` has the chat commands.

A user id here is the bot's own for a user (bot/identity.py), never a raw Kick id: a Kick
user without a linked Twitch login has a negative one. A login only means something together
with its platform, because the same name on Twitch and Kick can be two people.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Awaitable, Callable, Iterable

from sqlalchemy import delete, select
from twitchAPI.helper import first

from bot.config import KICK, TWITCH, get_settings
from bot.identity import Identities, UserChange, is_bot_user, is_owner_user, platform_of, subscribe
from database.identity import current_user_id, new_ban_id, twitch_ids_by_name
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
    platform: str = TWITCH  # whose login it is

    @property
    def name(self) -> str:
        """The login as chat should see it: `someone`, or `someone (Kick)`."""
        return user_name(self.login, self.platform)

    def active(self, now: datetime) -> bool:
        return self.expires_at is None or self.expires_at > now

    def covers(self, command: str) -> bool:
        """Whether this bans `command`: itself, a command it is a subcommand of, or everything."""
        return self.target in (ALL_COMMANDS, command) or command.startswith(self.target + " ")

    def is_for(self, login: str, user_id: str | int | None, platform: str | None = None) -> bool:
        """Whether this user is the banned one: by user id, or by login when an id is missing.

        `platform` is the login's. Without it, it's the one the id is from.
        """
        if self.user_id is not None and user_id is not None:
            return self.user_id == str(user_id)
        return self.has_login(login, platform or platform_of(user_id))

    def has_login(self, login: str, platform: str) -> bool:
        return bool(login) and self.platform == platform and self.login == login.lower()


def user_name(login: str, platform: str) -> str:
    return f"{login} (Kick)" if platform == KICK else login


def _from_row(row: CommandBanRow) -> CommandBan:
    return CommandBan(
        id=row.id, login=row.login, user_id=row.user_id, target=row.target, reason=row.reason,
        added_by=row.added_by, added_at=row.added_at, expires_at=row.expires_at, platform=row.platform or TWITCH,
    )


class CommandBans:
    """The ban list. Reads are from memory; the list is replaced whole, so any thread may read it."""

    def __init__(self, session_factory=None):
        self._session_factory = session_factory
        self._bans: tuple[CommandBan, ...] = ()
        self._gone: set[int] = set()  # the rows deleted by an id change or an unban. Ids aren't used again
        self._lock = threading.Lock()  # commands run on several threads' loops
        subscribe(self._user_changed)

    def session(self):
        """A session on the database the bans are in."""
        return (self._session_factory or get_async_session)()

    async def load(self) -> None:
        """Load the saved bans, first moving in those of the old `!control` and `!ask` lists."""
        now = utcnow()
        async with self.session() as session:
            moved = await move_old_command_bans(session)
            bans = [_from_row(row) for row in await load_command_bans(session)]
            await delete_command_bans(session, [b.id for b in bans if not b.active(now)])
        if moved:
            logger.info(f"Moved {moved} !control and !ask bans to the command ban list")
        with self._lock:
            self._bans = tuple(b for b in bans if b.active(now))

    def _user_changed(self, change: UserChange) -> None:
        """Take over what linking or unlinking a Kick user did to the saved bans."""
        saved = [_from_row(CommandBanRow(**row)) for row in change.bans.saved]
        ids = {*change.bans.removed, *(b.id for b in saved)}
        if ids:
            with self._lock:
                self._bans = (
                    *(b for b in self._bans if b.id not in ids), *(b for b in saved if b.id not in self._gone),
                )
                self._gone.update(change.bans.removed)

    def active(self) -> list[CommandBan]:
        """Every ban in force, by login and then command."""
        now = utcnow()
        return sorted((b for b in self._bans if b.active(now)), key=lambda b: (b.login, b.target))

    def find(
        self, login: str, user_id: str | int | None, command: str, platform: str | None = None,
    ) -> CommandBan | None:
        """The ban that keeps this user from `command` (its own name, not an alias), or None.

        `platform` is where `login` is from. Give it for a Kick chatter: a linked one's id is
        a Twitch id, and doesn't tell.
        """
        command = command.lower()
        now = utcnow()
        found = [b for b in self._bans if b.covers(command) and b.is_for(login, user_id, platform) and b.active(now)]
        if found and is_owner_user(user_id):
            return None  # `ban` refuses them, but linking a banned Kick account can bring one along
        # The one that lasts longest, so the reply doesn't promise an earlier end
        return max(found, key=lambda b: b.expires_at or datetime.max, default=None)

    def is_banned(
        self, login: str, user_id: str | int | None, command: str, platform: str | None = None,
    ) -> bool:
        return self.find(login, user_id, command, platform) is not None

    def of_user(self, login: str, user_id: str | None, platform: str | None = None) -> list[CommandBan]:
        """A user's bans. When their id has none, those saved under `login`: a name since given up."""
        bans = self.active()
        platform = platform or platform_of(user_id)
        return (
            [b for b in bans if b.is_for(login, user_id, platform)]
            or [b for b in bans if b.has_login(login, platform)]
        )

    def logins_banned_from(self, command: str) -> list[str]:
        return sorted({b.name for b in self.active() if b.covers(command)})

    async def ban(
        self, login: str, user_id: str | None, targets: Iterable[str], *, added_by: str | None = None,
        reason: str | None = None, expires_at: datetime | None = None, platform: str | None = None,
    ) -> None:
        """Ban a user from each of `targets`, replacing the bans they have from those.

        Raises:
            CommandError: The user is the bot or its owner.
        """
        login = login.lower()
        platform = platform or platform_of(user_id)
        if _is_protected(login, user_id, platform):
            raise CommandError(f"{user_name(login, platform)} can't be banned.")
        if user_id is None:
            # Twitch didn't answer: keep the id an earlier ban found
            user_id = next((b.user_id for b in self._bans if b.has_login(login, platform) and b.user_id), None)
        targets = set(targets)
        async with self.session() as session:
            # Deletes nothing, but takes the write lock, so that linking the user's Kick account
            # can't move their other bans to another id between this and the commit
            await session.execute(delete(CommandBanRow).where(CommandBanRow.id < 0))
            if user_id is not None:
                user_id = await current_user_id(session, str(user_id))
            old = {b.id for b in self._bans if b.target in targets and b.is_for(login, user_id, platform)}
            if user_id is not None:
                old |= set((await session.execute(select(CommandBanRow.id).where(
                    CommandBanRow.user_id == user_id, CommandBanRow.target.in_(targets),
                ))).scalars())
            rows = [
                CommandBanRow(
                    id=new_ban_id(), login=login, platform=None if platform == TWITCH else platform, user_id=user_id, target=target,
                    reason=reason, added_by=added_by, added_at=utcnow(), expires_at=expires_at,
                )
                for target in sorted(targets)
            ]
            await delete_command_bans(session, old)
            session.add_all(rows)
            await session.flush()
            new = tuple(_from_row(row) for row in rows)
        with self._lock:
            # An id change right after the commit may have been here first
            have = {b.id for b in self._bans} | self._gone
            self._bans = tuple(b for b in self._bans if b.id not in old) + tuple(b for b in new if b.id not in have)
        logger.info(f"{added_by} banned {user_name(login, platform)} (id {user_id}) from {sorted(targets)} until {expires_at}: {reason}")

    async def unban(
        self, login: str, user_id: str | None, targets: Iterable[str] | None = None, *, by: str | None = None,
        platform: str | None = None,
    ) -> list[CommandBan]:
        """Lift a user's bans from `targets`, or all of them when None. Returns the lifted bans."""
        wanted = None if targets is None else set(targets)
        lifted = [b for b in self.of_user(login, user_id, platform) if wanted is None or b.target in wanted]
        if not lifted:
            return []
        ids = {b.id for b in lifted}
        async with self.session() as session:
            await delete_command_bans(session, ids)
        with self._lock:
            self._gone |= ids
            self._bans = tuple(b for b in self._bans if b.id not in ids)
        logger.info(f"{by} lifted the bans of {login} (id {user_id}) from {[b.target for b in lifted]}")
        return lifted


def _is_protected(login: str, user_id: str | None, platform: str) -> bool:
    """Whether this is the bot's or its owner's account."""
    if is_owner_user(user_id) or is_bot_user(user_id):
        return True
    # The setting is a Twitch name. On Kick anybody may have it
    return platform == TWITCH and login == (get_settings().owner_twitch_username or "").lower()


async def _ask_twitch(g_ctx: GlobalContext, login: str) -> tuple[bool, str | None]:
    """Whether Twitch answered, and the id it gave for `login`."""
    if g_ctx.bot_twitch is None:
        logger.info(f"Not looking up the Twitch id of {login}: Twitch isn't connected")
        return False, None
    try:
        user = await first(g_ctx.bot_twitch.get_users(logins=[login]))
    except Exception:
        logger.warning(f"Could not look up the Twitch id of {login}", exc_info=True)
        return False, None
    return True, str(user.id) if user is not None else None


async def lookup_twitch_id(g_ctx: GlobalContext, login: str) -> str | None:
    """The Twitch user id of `login`, or None when there's no such user or Twitch can't say."""
    return (await _ask_twitch(g_ctx, login))[1]


# --- [ finding a user by name ] -----------------------------------------------

TWITCH_LOGIN_RE = re.compile(r"^[a-z0-9_]{1,25}$")
KICK_LOGIN_RE = re.compile(r"^@?[a-z0-9_-]{1,30}$")  # some bots' names begin with an @


@dataclass(frozen=True)
class FoundUser:
    """A user named in chat."""
    login: str
    platform: str  # where the login is from
    user_id: str | None  # None when only the name is known

    @property
    def name(self) -> str:
        """The login as chat should see it: `someone`, or `someone (Kick)`."""
        return user_name(self.login, self.platform)


async def find_user(
    g_ctx: GlobalContext, text: str, *, prefer: str | None = TWITCH,
    twitch_lookup: Callable[[str], Awaitable[str | None]] | None = None,
) -> FoundUser:
    """The user that `name`, `@name`, `twitch:name` or `kick:name` stands for.

    A plain name is somebody on `prefer` (the platform of the chat it was said in), or
    somebody on the other one when `prefer` has nobody of that name. A name nobody was found
    by is given back without an id. Twitch names are looked up on Twitch, or while it can't be
    asked, among the players the bot has seen. Kick names are always looked up among those
    (`Identities`).

    Args:
        prefer: TWITCH, KICK, or None for a name that has to be just one user's.
        twitch_lookup: Asks Twitch, in place of `lookup_twitch_id`.

    Raises:
        CommandError: It isn't a name, or more than one user has it.
    """
    text = text.replace("\U000e0000", "").strip()  # what some chat clients add to repeat a message
    given, _, rest = text.partition(":")
    platform = given.lower() if rest and given.lower() in (TWITCH, KICK) else None
    name = (rest if platform else text).strip().lower()
    twitch_name = name.lstrip("@")

    on_kick = on_twitch = None
    if platform != TWITCH and KICK_LOGIN_RE.match(name):
        on_kick = _find_on_kick(g_ctx, name)
    if platform != KICK and TWITCH_LOGIN_RE.match(twitch_name):
        if not (platform is None and prefer == KICK and on_kick is not None):
            user_id = await _find_on_twitch(g_ctx, twitch_name, twitch_lookup)
            on_twitch = FoundUser(twitch_name, TWITCH, user_id)
    elif platform == TWITCH or on_kick is None and not KICK_LOGIN_RE.match(name):
        raise CommandError(f"'{text}' is not a {'Kick' if platform == KICK or prefer == KICK else 'Twitch'} username")

    if platform == KICK:
        return on_kick or FoundUser(twitch_name, KICK, None)
    if platform == TWITCH:
        return on_twitch
    known_on_twitch = on_twitch is not None and on_twitch.user_id is not None
    if on_kick is not None and known_on_twitch and on_kick.user_id != on_twitch.user_id and prefer is None:
        raise CommandError(f"There is a {twitch_name} on both, say twitch:{twitch_name} or kick:{twitch_name}")
    if on_kick is not None and (prefer == KICK or not known_on_twitch):
        return on_kick
    if on_twitch is not None and (prefer != KICK or known_on_twitch):
        return on_twitch
    if prefer != KICK:
        raise CommandError(f"'{text}' is not a Twitch username")
    return FoundUser(twitch_name, KICK, None)


def _find_on_kick(g_ctx: GlobalContext, name: str) -> FoundUser | None:
    identities = getattr(g_ctx.ravenfall_manager, "identities", None)
    if not isinstance(identities, Identities):
        return None
    for login in dict.fromkeys((name, name.lstrip("@"))):  # "@ravenfall" isn't "ravenfall"
        found = identities.by_login(login)
        if len(found) > 1:
            raise CommandError(f"More than one Kick user has had the name {login}")
        if found:
            return FoundUser(login, KICK, str(found[0].user_id))
    return None


async def _find_on_twitch(g_ctx: GlobalContext, login: str, twitch_lookup) -> str | None:
    if twitch_lookup is not None:
        user_id = await twitch_lookup(login)
        answered = user_id is not None or g_ctx.bot_twitch is not None
    else:
        answered, user_id = await _ask_twitch(g_ctx, login)
    if answered:
        return user_id
    async with g_ctx.command_bans.session() as session:
        seen = await twitch_ids_by_name(session, login)
    # Several people had the name at different times: only the name is sure then
    return str(seen[0]) if len(seen) == 1 else None
