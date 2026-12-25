"""Who a Kick user is to the rest of the bot.

Everything the bot keeps about people (credits, bans, reminders, ...) is under one number,
a user's id (`UserId`):

- for a Twitch user, their Twitch id;
- for a Kick user whose Ravenfall account is linked to a Twitch login, that Twitch id;
- for any other Kick user, the negative of their Kick id.

Kick and Twitch ids are both plain positive numbers that say nothing about each other: one
person's Kick id can be another's Twitch id, or the owner's. So a Kick id is a `KickId`,
which no table takes, until `Identities.resolve` has turned it into a `UserId`.

Only RavenNest says who is linked, in the logins (`connections`) it lists for an account,
and only an answer that lists the Kick login itself counts. A name proves nothing (the same
one on Twitch and Kick can be two people), and neither does the account id a RavenBot
message carries: that says which account to ask RavenNest about. RavenNest has no lookup by
Kick id, so somebody the bot has only seen in chat stays unlinked until their account shows
up, from a command to the game or from a character playing in a Kick town.

When somebody turns out to be linked, everything under their negative id moves to the Twitch
id at once (`database.identity.merge_user`). When they aren't linked any more they get their
negative id back, with nothing under it: what moved stays with the Twitch account, and their
bans come along.

`Identities` works on the loop `start()` ran on; `resolve` may be called from any.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import weakref
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Iterable, Mapping, NewType

from sqlalchemy import select, update

from database.identity import (
    BanChanges, adopt_name_bans, copy_bans, ensure_user, merge_user, tie_character,
)
from database.models import Character, IdentityChange, KickIdentity
from database.session import get_async_session

from .config import KICK, TWITCH, get_settings
from .creditlocks import credit_locks

logger = logging.getLogger(__name__)

# The id a user's data is under: a Twitch id, or the negative of a Kick id
UserId = NewType("UserId", int)

NO_ACCOUNT = "00000000-0000-0000-0000-000000000000"

# How long RavenNest's word on somebody is taken before asking again when they use a command.
# Short for the unlinked, who may have just linked and want their credits.
UNLINKED_RECHECK = timedelta(minutes=10)
LINKED_RECHECK = timedelta(hours=1)
# How often the owner of a character playing in a Kick town is looked up
CHARACTER_RECHECK = 12 * 3600.0
UNLINKED_CHARACTER_RECHECK = 3600.0

REQUEST_TIMEOUT = 10.0
# How long `resolve` waits for RavenNest before going by what's known
RESOLVE_WAIT = 5.0
# After RavenNest didn't answer
RETRY_AFTER = 60.0
# A merge that had to wait for a purchase or an exchange
MERGE_RETRY = 15.0
# Between two character lookups, so a full town doesn't come as a burst
LOOKUP_GAP = 0.5


def utcnow() -> datetime:
    """Now, as the naive UTC the tables hold."""
    return datetime.now(UTC).replace(tzinfo=None)


# --- [ ids ] ------------------------------------------------------------------

@dataclass(frozen=True, order=True)
class KickId:
    """A Kick user id. Not a number, so that it can't be used as one of the bot's user ids."""

    value: int

    def __post_init__(self):
        if isinstance(self.value, bool) or not isinstance(self.value, int) or self.value <= 0:
            raise ValueError(f"Not a Kick user id: {self.value!r}")

    @classmethod
    def parse(cls, value: Any) -> KickId:
        """From what Kick, the game or RavenBot sent.

        Raises:
            ValueError: It isn't a positive number.
        """
        text = str(value).strip()
        if not (text.isascii() and text.isdigit()):
            raise ValueError(f"Not a Kick user id: {value!r}")
        return cls(int(text))

    @classmethod
    def try_parse(cls, value: Any) -> KickId | None:
        try:
            return cls.parse(value)
        except ValueError:
            return None

    @property
    def own_user_id(self) -> UserId:
        """The user id of this Kick user while they have no linked Twitch login."""
        return UserId(-self.value)

    def __str__(self) -> str:
        return str(self.value)


def _number(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def is_kick_only(user_id: int | str | None) -> bool:
    """Whether a user id is a Kick user's without a linked Twitch login. Twitch doesn't know such an id."""
    number = _number(user_id)
    return number is not None and number < 0


def kick_id_of(user_id: int | str | None) -> KickId | None:
    """The Kick id in a negative user id, None for any other."""
    number = _number(user_id)
    return KickId(-number) if number is not None and number < 0 else None


def platform_of(user_id: int | str | None) -> str:
    """The platform a user id comes from."""
    return KICK if is_kick_only(user_id) else TWITCH


def current_user_id(user_id: int | str) -> str:
    """The id a user goes by now: the Twitch id a Kick user's was merged into, or `user_id`. From memory."""
    return credit_locks.current(user_id)


def chat_platform(event: Any) -> str:
    """The platform of a chat event: KICK or TWITCH."""
    name = getattr(getattr(event, "platform", None), "name", "")
    return KICK if str(name).lower() == KICK else TWITCH


# --- [ the owner and the bot ] ------------------------------------------------

def is_owner(platform: str | None, platform_id: Any) -> bool:
    """Whether a chatter is the bot's owner, by the id their platform gave them."""
    return _is_account(platform, platform_id, get_settings().owner_twitch_id, get_settings().owner_kick_id)


def is_bot(platform: str | None, platform_id: Any) -> bool:
    """Whether a chatter is the bot itself, by the id their platform gave them."""
    return _is_account(platform, platform_id, get_settings().bot_user_id, get_settings().kick_bot_user_id)


def _is_account(platform: str | None, platform_id: Any, twitch_id: Any, kick_id: Any) -> bool:
    wanted = {TWITCH: twitch_id, KICK: kick_id}.get((platform or "").lower())
    return bool(wanted) and platform_id is not None and str(platform_id) == str(wanted)


def _is_user(user_id: Any, twitch_id: Any, kick_id: Any) -> bool:
    if user_id is None:
        return False
    ids = {str(twitch_id)} if twitch_id else set()
    kick = KickId.try_parse(kick_id) if kick_id else None
    if kick is not None:
        ids |= {str(kick.own_user_id), current_user_id(kick.own_user_id)}
    return str(user_id) in ids


def is_owner_user(user_id: int | str | None) -> bool:
    """Whether a user id (not a Kick id) is the bot's owner's."""
    return _is_user(user_id, get_settings().owner_twitch_id, get_settings().owner_kick_id)


def is_bot_user(user_id: int | str | None) -> bool:
    """Whether a user id (not a Kick id) is the bot's own."""
    return _is_user(user_id, get_settings().bot_user_id, get_settings().kick_bot_user_id)


def is_ravenbot_user(user_id: int | str | None) -> bool:
    """Whether a user id (not a Kick id) is RavenBot's."""
    return _is_user(user_id, get_settings().ravenbot_user_id, get_settings().kick_ravenbot_user_id)


# --- [ changes ] --------------------------------------------------------------

@dataclass(frozen=True)
class UserChange:
    """Something about a Kick user's id changed in the database.

    `old_id` and `new_id` are the same when only their bans changed.
    """

    kick: KickId
    old_id: UserId
    new_id: UserId
    bans: BanChanges = field(default_factory=BanChanges)

    @property
    def merged(self) -> bool:
        """Whether the data of `old_id` moved to `new_id`. Otherwise `new_id` starts empty but for bans."""
        return self.old_id < 0 < self.new_id


_listeners: list[weakref.WeakMethod] = []


def subscribe(listener: Callable[[UserChange], None]) -> None:
    """Call a bound method with each `UserChange`, before anyone gets the new id.

    For what's kept in memory by user id. It runs on the main loop's thread and must be
    quick. The method's object isn't kept alive.
    """
    _listeners.append(weakref.WeakMethod(listener))


def _notify(change: UserChange) -> None:
    for ref in list(_listeners):
        listener = ref()
        if listener is None:
            _listeners.remove(ref)
            continue
        try:
            listener(change)
        except Exception:
            logger.exception(f"Couldn't tell {listener.__qualname__} about {change}")


# --- [ RavenNest's accounts ] --------------------------------------------------

@dataclass(frozen=True)
class Login:
    platform_id: str
    name: str | None


@dataclass(frozen=True)
class Account:
    """A Ravenfall account's logins, as RavenNest listed them with one of its characters."""

    account_id: str
    char_id: str
    twitch: tuple[Login, ...]
    kick: tuple[Login, ...]

    @classmethod
    def from_player(cls, data: Mapping[str, Any]) -> Account | None:
        """From RavenNest's player JSON, or None when it doesn't list the account's logins."""
        connections = data.get("connections")
        account_id, char_id = data.get("userId"), data.get("id")
        if not isinstance(connections, list) or not account_id or not char_id:
            return None
        logins: dict[str, list[Login]] = {TWITCH: [], KICK: []}
        for connection in connections:
            platform = str(connection.get("platform") or "").lower()
            platform_id = str(connection.get("platformId") or "")
            if platform in logins and KickId.try_parse(platform_id) is not None:  # Twitch ids look the same
                logins[platform].append(Login(platform_id, connection.get("platformUserName") or None))
        return cls(str(account_id).lower(), str(char_id).lower(), tuple(logins[TWITCH]), tuple(logins[KICK]))

    @property
    def twitch_id(self) -> UserId | None:
        """The Twitch login. RavenNest allows one per account, so with more it can't be told whose it is."""
        return UserId(int(self.twitch[0].platform_id)) if len(self.twitch) == 1 else None


@dataclass(frozen=True)
class Identity:
    """A Kick user as the bot knows them."""

    kick: KickId
    user_id: UserId
    login: str | None = None  # their Kick login, None until chat or RavenNest said it
    display_name: str | None = None
    color: str | None = None
    account_id: str | None = None  # their Ravenfall account, once RavenNest confirmed it
    char_id: str | None = None
    checked_at: datetime | None = None

    @property
    def linked(self) -> bool:
        return self.user_id > 0


def _identity(row: KickIdentity) -> Identity:
    return Identity(
        KickId(row.kick_id), UserId(row.user_id), row.login, row.display_name, row.color, row.account_id,
        row.char_id, row.checked_at,
    )


class MergeBusy(Exception):
    """A merge has to wait: one of the two ids is spending credits or in an exchange."""


# --- [ the service ] ----------------------------------------------------------

class Identities:
    """The bot's Kick users. One per process (`RFChannelManager.identities`)."""

    def __init__(self, ravennest: Any, session_factory=None, *, clock: Callable[[], float] = time.monotonic):
        self._ravennest = ravennest
        self._session_factory = session_factory
        self._clock = clock
        self._loop: asyncio.AbstractEventLoop | None = None
        self._known: dict[int, Identity] = {}  # by Kick id. Every one there is
        self._hints: dict[int, str] = {}  # the account RavenBot named for a Kick id, unconfirmed
        self._asked_hints: dict[int, tuple[str, float]] = {}  # the last one asked about, and until when that counts
        self._checks: dict[int, asyncio.Task[None]] = {}
        self._retry_at: dict[int, float] = {}
        self._write_lock = asyncio.Lock()  # one change at a time
        self._tasks: set[asyncio.Task] = set()
        self._worker: asyncio.Task | None = None
        # Characters to look up, the unknown ones first, and when each may be again
        self._queue: dict[str, bool] = {}
        self._queue_lock = threading.Lock()
        self._queued: asyncio.Event = asyncio.Event()
        self._char_next: dict[str, float] = {}

    def _session(self):
        return (self._session_factory or get_async_session)()

    # --- start and stop ---

    async def start(self) -> None:
        """Load the known users and begin looking characters up, on the running loop."""
        self._loop = asyncio.get_running_loop()
        try:
            await self.load()
        except Exception:
            # The towns go on without. Each user is read from the database when they turn up
            logger.exception("Couldn't load the known Kick users")
        if self._worker is None:
            self._worker = asyncio.create_task(self._look_up_characters(), name="identities")

    async def load(self) -> None:
        self._loop = self._loop or asyncio.get_running_loop()
        async with self._session() as session:
            rows = (await session.execute(select(KickIdentity))).scalars()
            self._known = {row.kick_id: _identity(row) for row in rows}
        for identity in self._known.values():
            credit_locks.set_alias(identity.kick.own_user_id, identity.user_id)

    async def stop(self) -> None:
        tasks = [t for t in (self._worker, *self._tasks, *self._checks.values()) if t is not None]
        self._worker = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, coro) -> asyncio.Task:
        async def run():
            try:
                await coro
            except Exception:
                logger.exception("Couldn't update a Kick user's identity")
        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # --- what is known ---

    def known(self, kick: KickId) -> Identity | None:
        """What is known about a Kick user, without asking anyone. From any thread."""
        return self._known.get(kick.value)

    def by_login(self, login: str) -> list[Identity]:
        """The Kick users last seen under a login. Several when the name changed hands."""
        wanted = login.lower()
        return [i for i in list(self._known.values()) if i.login == wanted]

    def kick_id_for(self, user_id: int | str | None) -> KickId | None:
        """The Kick id of a user, linked or not. None for somebody without a (known) Kick login."""
        if (own := kick_id_of(user_id)) is not None:
            return own
        number = _number(user_id)
        return next((i.kick for i in list(self._known.values()) if i.user_id == number), None)

    # --- resolving ---

    async def resolve(
        self, kick: KickId, *, login: str | None = None, display_name: str | None = None,
        color: str | None = None, account_id: str | None = None,
    ) -> Identity:
        """Who a Kick chatter is. `Identity.user_id` is the id for everything else in the bot.

        Asks RavenNest again about somebody it hasn't for a while, for `RESOLVE_WAIT` at
        most. While RavenNest is down, what's known goes on being used, and somebody new is
        unlinked until it answers.

        Args:
            kick: Their Kick id.
            login, display_name, color: As Kick's chat gave them. Not the names in a
                RavenBot message, whose `Username` can be the Ravenfall account's.
            account_id: The Ravenfall account the official RavenBot named, to ask about.
        """
        if not isinstance(kick, KickId):
            raise TypeError(f"resolve() takes a KickId, not {kick!r}")
        work = self._resolve(kick, login, display_name, color, account_id)
        if self._loop is None or self._loop is asyncio.get_running_loop():
            return await work
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(work, self._loop))

    async def _resolve(self, kick, login, display_name, color, account_id) -> Identity:
        await self._remember(kick, login, display_name, color)
        self._hint(kick, account_id)
        if self._due(self._known[kick.value]):
            # Not cancelled when it takes too long: the next command has the answer
            await asyncio.wait({self._check(kick)}, timeout=RESOLVE_WAIT)
        return self._known[kick.value]

    def note_sender(self, sender: Mapping[str, Any]) -> None:
        """Remember the sender of a Kick command to the game. Never blocks; from the main loop."""
        kick = KickId.try_parse(sender.get("PlatformId"))
        if kick is None or (sender.get("Platform") or "").lower() != KICK:
            return
        # `Username` can be the Ravenfall account's name, so it isn't kept as their login
        self._spawn(self._note(
            kick, sender.get("DisplayName") or None, sender.get("Color") or None, sender.get("Id"),
        ))

    async def _note(self, kick: KickId, display_name, color, account_id) -> None:
        await self._remember(kick, None, display_name, color)
        self._hint(kick, account_id)
        if self._due(self._known[kick.value]):
            await self._check(kick)

    def _hint(self, kick: KickId, account_id: Any) -> None:
        account_id = str(account_id or "").lower()
        if len(account_id) != len(NO_ACCOUNT) or account_id == NO_ACCOUNT:
            return
        asked, until = self._asked_hints.get(kick.value, ("", 0.0))
        if account_id != self._known[kick.value].account_id and (account_id != asked or self._clock() >= until):
            self._hints[kick.value] = account_id

    def _due(self, identity: Identity) -> bool:
        kick = identity.kick.value
        if self._clock() < self._retry_at.get(kick, 0):
            return False
        if kick in self._hints:
            return True
        if identity.char_id is None and identity.account_id is None:
            return False  # nothing to ask RavenNest about
        every = LINKED_RECHECK if identity.linked else UNLINKED_RECHECK
        return identity.checked_at is None or utcnow() - identity.checked_at >= every

    async def _remember(self, kick: KickId, login, display_name, color) -> None:
        """Save a Kick user the first time they're seen, and their names when they change."""
        login = login.lower() if login else None
        color = color if color and len(color) == 7 else None

        def is_new() -> bool:
            known = self._known.get(kick.value)
            return known is None or any(
                new is not None and new != old for new, old in (
                    (login, known.login), (display_name, known.display_name), (color, known.color))
            )

        if not is_new():
            return
        async with self._write_lock:
            if not is_new():
                return
            bans = BanChanges()
            # Kick logins are unique, so whoever had this one before has another now
            before = [i for i in self.by_login(login) if i.kick != kick] if login else []
            async with self._session() as session:
                row = await self._row(session, kick)
                await self._name(session, row, login, display_name, color, bans)
                if before:
                    await session.execute(
                        update(KickIdentity).where(KickIdentity.kick_id.in_([i.kick.value for i in before]))
                        .values(login=None).execution_options(synchronize_session=False)
                    )
                identity = _identity(row)
            self._publish(identity, bans)
            for other in before:
                self._known[other.kick.value] = replace(other, login=None)

    async def _row(self, session, kick: KickId) -> KickIdentity:
        """A Kick user's row, made if there is none, with the write lock held until the commit."""
        await session.execute(
            update(KickIdentity).where(KickIdentity.kick_id == kick.value).values(seen_at=utcnow())
            .execution_options(synchronize_session=False)
        )
        row = await session.get(KickIdentity, kick.value, populate_existing=True)
        if row is None:
            row = KickIdentity(kick_id=kick.value, user_id=kick.own_user_id, seen_at=utcnow())
            session.add(row)
            await session.flush()
        return row

    async def _name(self, session, row: KickIdentity, login, display_name, color, bans: BanChanges) -> None:
        if login and login != row.login:
            row.login = login
            await adopt_name_bans(session, KICK, login, row.user_id, bans)
        row.display_name = display_name or row.display_name
        row.color = color or row.color
        if row.user_id < 0:
            await ensure_user(
                session, row.user_id, name=row.login, display_name=row.display_name, color=row.color,
            )

    def _publish(self, identity: Identity, bans: BanChanges) -> None:
        """Make a committed change known: first to what's in memory by user id, then to `resolve`."""
        old = self._known.get(identity.kick.value)
        old_id = old.user_id if old is not None else identity.kick.own_user_id
        if old_id != identity.user_id:
            credit_locks.set_alias(identity.kick.own_user_id, identity.user_id)
        if old_id != identity.user_id or bans:
            _notify(UserChange(identity.kick, old_id, identity.user_id, bans))
        self._known[identity.kick.value] = identity

    # --- asking RavenNest ---

    async def _fetch(self, path: str) -> Account | None:
        """The account behind a character or an account id, None when RavenNest has nothing on it.

        Any RavenNest login may ask. Raises whatever kept it from answering.
        """
        data = await asyncio.wait_for(self._ravennest._get(path), REQUEST_TIMEOUT)
        if not data and not getattr(self._ravennest, "_auth", True):
            raise ConnectionError("not logged in to RavenNest yet")  # it gives {} then, as for no answer
        return Account.from_player(data) if isinstance(data, dict) and data else None

    def _check(self, kick: KickId) -> asyncio.Task[None]:
        """Ask RavenNest about a Kick user. One request at a time, shared by everyone asking."""
        task = self._checks.get(kick.value)
        if task is None or task.done():
            task = self._checks[kick.value] = asyncio.create_task(self._ask_about(kick))

            def forget(done: asyncio.Task) -> None:
                if self._checks.get(kick.value) is done:
                    del self._checks[kick.value]

            task.add_done_callback(forget)
        return task

    async def _ask_about(self, kick: KickId) -> None:
        known = self._known[kick.value]
        hint = self._hints.get(kick.value)
        # The character first: it stays the same when RavenNest merges two accounts, and the
        # account that was merged away has no characters to answer with
        paths = {f"/Players/{known.char_id}": None} if known.char_id else {}
        paths |= {f"/Players/v2/{account}/1": account for account in (hint, known.account_id) if account}
        answered: set[str] = set()
        try:
            for path, account_id in paths.items():
                if account_id in answered:
                    continue
                asked_at = utcnow()
                account = await self._fetch(path)
                if account is None:
                    continue
                answered.add(account.account_id)
                await self.apply(account, asked_at)
                if any(login.platform_id == str(kick) for login in account.kick):
                    break
            # Also when no answer was about them: it says nothing new, so what's known stays
            await self._checked(kick)
            if hint is not None:
                self._asked_hints[kick.value] = (hint, self._clock() + UNLINKED_RECHECK.total_seconds())
                if self._hints.get(kick.value) == hint:
                    del self._hints[kick.value]
            self._retry_at.pop(kick.value, None)
        except MergeBusy:
            self._retry_at[kick.value] = self._clock() + MERGE_RETRY
        except Exception as e:
            self._retry_at[kick.value] = self._clock() + RETRY_AFTER
            logger.warning(f"Couldn't ask RavenNest about Kick user {kick}: {e!r}")

    async def _checked(self, kick: KickId) -> None:
        async with self._write_lock:
            async with self._session() as session:
                row = await self._row(session, kick)
                row.checked_at = utcnow()
                bans, moved = BanChanges(), row.user_id > 0
                if moved:
                    # What something still under way wrote to the old id since the merge
                    await self._sweep(session, row, bans)
                identity = _identity(row)
            self._publish(identity, bans)

    async def _sweep(self, session, row: KickIdentity, bans: BanChanges) -> None:
        with credit_locks.frozen(row.user_id) as free:
            if free:
                await merge_user(session, -row.kick_id, row.user_id, bans)

    # --- acting on an answer ---

    async def apply(self, account: Account, asked_at: datetime) -> None:
        """Bring the ids of everyone an account's logins say something about up to date.

        Raises:
            MergeBusy: Somebody's credits couldn't be moved right now. Ask again soon.
        """
        async with self._write_lock:
            kicks = {int(login.platform_id): login for login in account.kick}
            twitch_ids = {int(login.platform_id) for login in account.twitch}
            # An account has one Kick login and a login one account, so whoever else had this
            # account or its Twitch login doesn't any more
            others = [
                known for known in self._known.values() if known.kick.value not in kicks
                and (known.account_id == account.account_id or (known.linked and known.user_id in twitch_ids))
            ]
            if any(other.checked_at is not None and other.checked_at > asked_at for other in others):
                return  # a later answer said it does
            for other in others:
                await self._set(other.kick, other.kick.own_user_id, None, None, asked_at)
            for kick_id, login in kicks.items():
                kick, known = KickId(kick_id), self._known.get(kick_id)
                user_id = account.twitch_id or kick.own_user_id
                if known is not None and known.user_id in twitch_ids:
                    user_id = known.user_id
                await self._set(kick, user_id, account, login.name, asked_at)

            owner = self._known[next(iter(kicks))].user_id if len(kicks) == 1 else account.twitch_id
            if owner is None:
                return
            async with self._session() as session:
                if owner > 0:
                    await self._ensure_twitch_user(session, owner, account)
                await tie_character(session, account.char_id, owner)

    @staticmethod
    async def _ensure_twitch_user(session, user_id: UserId, account: Account) -> None:
        name = next((login.name for login in account.twitch if login.platform_id == str(user_id)), None)
        await ensure_user(session, user_id, name=name.lower() if name else None, display_name=name)

    async def _set(
        self, kick: KickId, user_id: UserId, account: Account | None, login: str | None, asked_at: datetime,
    ) -> None:
        """Give a Kick user an id, in one transaction with everything that follows from it."""
        known = self._known.get(kick.value)
        if known is not None and known.checked_at is not None and known.checked_at > asked_at:
            return  # a later answer has been acted on
        changing = known is None or known.user_id != user_id
        ids = (kick.own_user_id, user_id) if changing and user_id > 0 else ()
        with credit_locks.frozen(*ids) as free:
            if not free:
                raise MergeBusy(f"Kick user {kick} or {user_id} is spending credits")
            bans = BanChanges()
            async with self._session() as session:
                row = await self._row(session, kick)
                old_id = row.user_id
                if old_id != user_id:
                    if old_id > 0:
                        await copy_bans(session, old_id, user_id, bans)
                    row.user_id = user_id
                    session.add(IdentityChange(
                        kick_id=kick.value, old_id=old_id, new_id=user_id,
                        account_id=account.account_id if account else row.account_id, changed_at=utcnow(),
                    ))
                    await session.flush()
                moved = 0
                if user_id > 0 and old_id != user_id:
                    await self._ensure_twitch_user(session, user_id, account)
                    name = next((i.name for i in account.twitch if i.platform_id == str(user_id)), None)
                    await adopt_name_bans(session, TWITCH, name, user_id, bans)
                    moved = await merge_user(session, kick.own_user_id, user_id, bans)
                # Chat knows their login better: RavenNest's is from when they last signed in there
                await self._name(session, row, login.lower() if login and not row.login else None, None, None, bans)
                row.account_id = account.account_id if account else None
                row.char_id = account.char_id if account else None
                row.checked_at = max(asked_at, row.checked_at or asked_at)
                identity = _identity(row)
            self._publish(identity, bans)
        if old_id != user_id:
            logger.info(f"Kick user {kick} ({identity.login}) went from {old_id} to {user_id}, {moved:,} credits moved")
            if old_id > 0:
                await self._recheck_characters(old_id)

    async def _recheck_characters(self, user_id: int) -> None:
        """Look up an unlinked account's characters again when next seen: they may not be `user_id`'s now."""
        async with self._session() as session:
            chars = (await session.execute(select(Character.id).where(Character.twitch_id == user_id))).scalars().all()
        for char_id in chars:
            self._char_next.pop(char_id, None)

    # --- characters ---

    def note_characters(self, char_ids: Iterable[str]) -> None:
        """Find out whose characters these are. For a Kick town's players, whose rows don't say.

        Cheap to call with a whole town again and again, from any thread: each character is
        looked up when first seen and then a few times a day, one by one. RavenNest says whose
        it is. The Kick id a game message has for a character doesn't, because the game also
        finds players by name and then gives them the id of whoever typed.
        """
        now = self._clock()
        with self._queue_lock:
            new = [c for c in char_ids if c and c not in self._queue and self._char_next.get(c, 0) <= now]
            for char_id in new:
                self._queue[char_id] = char_id in self._char_next
        if new and self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(self._queued.set)
            except RuntimeError:
                pass  # shutting down

    def _next_character(self) -> str | None:
        with self._queue_lock:
            if not self._queue:
                return None
            char_id = next((c for c, seen in self._queue.items() if not seen), next(iter(self._queue)))
            del self._queue[char_id]
            return char_id

    async def _look_up_characters(self) -> None:
        while True:
            char_id = self._next_character()
            if char_id is None:
                self._queued.clear()
                # Something may have been queued before the clear
                if not self._queue:
                    await self._queued.wait()
                continue
            try:
                answered = await self.look_up_character(char_id)
            except Exception:
                logger.exception(f"Couldn't look up the owner of character {char_id}")
                answered = True
            await asyncio.sleep(LOOKUP_GAP if answered else RETRY_AFTER)

    async def look_up_character(self, char_id: str) -> bool:
        """Tie a character to its owner. False when RavenNest didn't answer."""
        asked_at = utcnow()
        try:
            account = await self._fetch(f"/Players/{char_id}")
        except Exception as e:
            logger.warning(f"Couldn't ask RavenNest whose character {char_id} is: {e!r}")
            self._char_next[char_id] = self._clock() + RETRY_AFTER
            return False
        every = CHARACTER_RECHECK if account is not None and account.twitch else UNLINKED_CHARACTER_RECHECK
        self._char_next[char_id] = self._clock() + every
        if account is not None:
            try:
                await self.apply(account, asked_at)
            except MergeBusy:
                self._char_next[char_id] = self._clock() + MERGE_RETRY
        return True
