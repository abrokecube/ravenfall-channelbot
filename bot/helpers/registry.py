"""The helper accounts and their characters: which town each is in, its items, coins and desync.

Accounts and each character's last known town are saved in `helper_accounts` and
`helper_characters`. Everything else is what `refresh.py` last read from RavenNest,
kept in memory with its age: a failed read changes nothing.

- **Town**: the last town whose game showed the character. One that no game shows keeps its
  town, and `in_game` says so. A town that is restarting shows nobody, and its stock isn't gone.
- **Stock**: `town_stock` raises `StockUnknown` when it can't tell. It never answers 0 for that.
- **Uses**: `track_item_use` and `track_coin_use` take off what was just sent. A read that
  began before that may hold the count from before it, so it doesn't replace the count.

Characters and accounts are immutable and replaced whole, so any thread may read them.
The rest of the bot reads it through `source.py`, while HELPER_READS says so.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Callable

from database.models import HelperAccount as HelperAccountRow
from database.models import HelperCharacter as HelperCharacterRow
from database.session import get_async_session
from database.utils import (
    delete_helper_account,
    delete_helper_characters,
    load_helper_accounts,
    load_helper_characters,
    rename_helper_account,
    save_helper_characters,
)

logger = logging.getLogger(__name__)

# multichat's RANDOM_CHAR_BLACKLIST: accounts that are never picked at random
NEVER_RANDOM_LOGINS = frozenset({"potatbotat", "abrokecube"})

SCROLL_NAMES = (
    "Dungeon Scroll", "Raid Scroll", "Exp Multiplier Scroll", "Ferry Scroll", "Tower Boss Scroll",
)

# RavenNest has to leave a character out of this many full reads in a row before it's
# dropped, for example one that was put in storage on the website
MISSING_READS = 3


class StockUnknown(Exception):
    """What the helpers in a town have can't be told right now. Not the same as having nothing."""


@dataclass(frozen=True)
class HelperAccount:
    twitch_id: str
    login: str  # RavenNest's name for the account, lowercase
    never_random: bool = False


@dataclass(frozen=True)
class HelperItem:
    item_id: str
    name: str
    amount: int
    soulbound: bool = False
    enchantments: tuple[tuple[str, float], ...] = ()  # (stat, percentage)


@dataclass(frozen=True)
class HelperCharacter:
    char_id: str  # RavenNest's id, lowercase
    twitch_id: str
    login: str
    index: int  # 1-based
    town_id: str | None = None  # the last known town's channel id
    town_seen_at: datetime | None = None  # naive UTC; None while only the import says so
    # Whether a game shows it now; None when a town that might have it didn't answer
    in_game: bool | None = None

    # From RavenNest. `read_at` (time.time()) is None until the first read, and the rest means nothing then.
    read_at: float | None = None
    name: str = ""
    training: str | None = None
    items: tuple[HelperItem, ...] = ()  # not the equipped ones, which can't be sent
    coins: int = 0  # the account's, the same for all of its characters
    desync_s: float | None = None

    @property
    def label(self) -> str:
        return f"{self.login} #{self.index}"

    @property
    def item_count(self) -> int:
        return sum(item.amount for item in self.items)


@dataclass(frozen=True)
class TownStock:
    """What the helpers in a town have."""

    items: Mapping[str, int]  # item id -> amount
    names: Mapping[str, str]  # item id -> name
    coins: int
    oldest_read_at: float | None  # the age of the oldest count in it; None for a town without helpers
    # Characters in the town that haven't been read since the bot started, so aren't counted
    unread: tuple[str, ...] = ()

    @property
    def scrolls(self) -> dict[str, int]:
        counts = dict.fromkeys(SCROLL_NAMES, 0)
        for item_id, amount in self.items.items():
            if self.names[item_id] in counts:
                counts[self.names[item_id]] += amount
        return counts


@dataclass
class _Changes:
    """What hasn't been written to the database yet."""

    characters: set[str] = field(default_factory=set)
    dropped: set[str] = field(default_factory=set)
    logins: set[str] = field(default_factory=set)  # Twitch ids of renamed accounts

    def __bool__(self) -> bool:
        return bool(self.characters or self.dropped or self.logins)


def utcnow() -> datetime:
    """Now, as the naive UTC the tables hold."""
    return datetime.now(UTC).replace(tzinfo=None)


class HelperRegistry:
    def __init__(self, session_factory=None, *, clock: Callable[[], float] = time.time):
        self._session_factory = session_factory
        self.clock = clock
        self._lock = threading.RLock()  # commands run on several threads' loops
        self._accounts: dict[str, HelperAccount] = {}
        self._characters: dict[str, HelperCharacter] = {}
        self.loaded = False  # the saved accounts have been read
        self.last_round_at: float | None = None  # when every account had last been tried
        # Counts uses, so a read can tell which came after it began (`mark`)
        self._uses = 0
        self._item_uses: dict[tuple[str, str], int] = {}  # (character, item) -> its last use
        self._coin_uses: dict[str, int] = {}  # account -> its last use
        self._missing: dict[str, int] = {}  # character -> full reads in a row without it
        self._unsaved = _Changes()

    def _session(self):
        return (self._session_factory or get_async_session)()

    # Reading

    def accounts(self) -> list[HelperAccount]:
        with self._lock:
            return sorted(self._accounts.values(), key=lambda a: a.login)

    def account(self, who: str) -> HelperAccount | None:
        """The account with this Twitch id or login."""
        who = who.lower()
        with self._lock:
            return self._accounts.get(who) or next((a for a in self._accounts.values() if a.login == who), None)

    def characters(self, *, town_id: str | None = None, twitch_id: str | None = None) -> list[HelperCharacter]:
        """The characters, by account and number: all of them, or a town's or an account's."""
        with self._lock:
            found = [
                c for c in self._characters.values()
                if (town_id is None or c.town_id == town_id) and (twitch_id is None or c.twitch_id == twitch_id)
            ]
        return sorted(found, key=lambda c: (c.login, c.index))

    def known_characters(self) -> list[HelperCharacter]:
        """Every character, of which some may not have been read yet.

        Raises:
            StockUnknown: The accounts aren't loaded or there are none.
        """
        if not self.loaded:
            raise StockUnknown("The helper accounts aren't loaded yet")
        if not self.accounts():
            raise StockUnknown("There are no helper accounts")
        return self.characters()

    def town_characters(self, town_id: str) -> list[HelperCharacter]:
        """The characters in a town, of which some may not have been read yet.

        Raises:
            StockUnknown: The accounts aren't loaded, there are none, they haven't all been
                tried once yet, or none of the town's could be read.
        """
        here = [c for c in self.known_characters() if c.town_id == town_id]
        if self.last_round_at is None:
            raise StockUnknown("The helper accounts are still being read")
        if here and all(c.read_at is None for c in here):
            raise StockUnknown("None of the helpers in this town could be read")
        return here

    def town_stock(self, town_id: str) -> TownStock:
        """What the helpers in a town have, equipped items left out. Raises as `town_characters` does."""
        here = self.town_characters(town_id)
        read = [c for c in here if c.read_at is not None]
        items: dict[str, int] = {}
        names: dict[str, str] = {}
        for item in (item for c in read for item in c.items):
            items[item.item_id] = items.get(item.item_id, 0) + item.amount
            names[item.item_id] = item.name
        return TownStock(
            items=items,
            names=names,
            coins=sum({c.twitch_id: c.coins for c in read}.values()),
            oldest_read_at=min((c.read_at for c in read), default=None),
            unread=tuple(c.label for c in here if c.read_at is None),
        )

    # Uses

    def track_item_use(self, char_id: str, item_id: str, amount: int) -> bool:
        """Take off items a character just sent or used. False if it isn't known to have any."""
        with self._lock:
            self._uses += 1
            self._item_uses[char_id, item_id] = self._uses
            char = self._characters.get(char_id)
            if char is None or not any(item.item_id == item_id for item in char.items):
                return False
            left = max(0, amount)
            items = []
            for item in char.items:
                if item.item_id == item_id and left:
                    used = min(left, item.amount)
                    left -= used
                    item = replace(item, amount=item.amount - used)
                if item.amount > 0:
                    items.append(item)
            self._characters[char_id] = replace(char, items=tuple(items))
            return True

    def track_coin_use(self, twitch_id: str, amount: int) -> bool:
        """Take off coins an account just sent, for all of its characters. False if it hasn't been read."""
        with self._lock:
            self._uses += 1
            self._coin_uses[twitch_id] = self._uses
            read = [c for c in self._characters.values() if c.twitch_id == twitch_id and c.read_at is not None]
            for char in read:
                self._characters[char.char_id] = replace(char, coins=max(0, char.coins - max(0, amount)))
            return bool(read)

    def mark(self) -> int:
        """Call before reading from RavenNest and pass the result to `apply_read`."""
        with self._lock:
            return self._uses

    # Changes from RavenNest and the games

    def apply_read(
        self, twitch_id: str, characters: Iterable[HelperCharacter], *, mark: int, complete: bool,
    ) -> None:
        """Take in what RavenNest said about an account.

        Args:
            twitch_id: The account.
            characters: The characters that were read. Their town fields are ignored.
            mark: `mark()` from before the read. Counts used since then are kept.
            complete: Whether every character slot was read without an error.
        """
        characters = list(characters)
        with self._lock:
            account = self._accounts.get(twitch_id)
            if account is None:
                return  # removed while it was being read
            for new in characters:
                self._apply_character(new, mark)
            if characters and characters[0].login != account.login:
                login = characters[0].login
                logger.info(f"Helper account {account.login} is called {login} now")
                self._accounts[twitch_id] = replace(account, login=login)
                self._unsaved.logins.add(twitch_id)
                for char in self.characters(twitch_id=twitch_id):
                    self._characters[char.char_id] = replace(char, login=login)
            # No characters at all is what RavenNest's client also says when it isn't logged in
            if complete and characters:
                self._drop_missing(twitch_id, {c.char_id for c in characters})

    def _apply_character(self, new: HelperCharacter, mark: int) -> None:
        old = self._characters.get(new.char_id)
        used = {item for (char, item), use in self._item_uses.items() if char == new.char_id and use > mark}
        coins_used = self._coin_uses.get(new.twitch_id, 0) > mark
        if old is None or old.read_at is None:
            if used or coins_used:
                return  # there's no earlier count to keep instead, so wait for the next read
        else:
            if used:
                kept = [i for i in old.items if i.item_id in used]
                new = replace(new, items=tuple([i for i in new.items if i.item_id not in used] + kept))
            if coins_used:
                new = replace(new, coins=old.coins)
        self._characters[new.char_id] = replace(
            new,
            town_id=old.town_id if old else None,
            town_seen_at=old.town_seen_at if old else None,
            in_game=old.in_game if old else None,
        )
        if old is None or old.index != new.index:
            self._unsaved.characters.add(new.char_id)
            self._unsaved.dropped.discard(new.char_id)

    def _drop_missing(self, twitch_id: str, read: Collection[str]) -> None:
        for char in self.characters(twitch_id=twitch_id):
            if char.char_id in read:
                self._missing.pop(char.char_id, None)
                continue
            missing = self._missing.get(char.char_id, 0) + 1
            self._missing[char.char_id] = missing
            if missing >= MISSING_READS:
                logger.info(f"{char.label} is no longer one of the account's active characters")
                self._forget([char.char_id])
                self._unsaved.dropped.add(char.char_id)
                self._unsaved.characters.discard(char.char_id)

    def _forget(self, char_ids: Iterable[str]) -> None:
        for char_id in char_ids:
            self._characters.pop(char_id, None)
            self._missing.pop(char_id, None)

    def finish_round(self) -> None:
        """Every account has been tried once more."""
        self.last_round_at = self.clock()

    def place(self, towns: Mapping[str, Collection[str] | None]) -> None:
        """Take in who the games show.

        Args:
            towns: Each town's channel id with the character ids in its game, or None if it didn't answer.
        """
        everyone_answered = all(ids is not None for ids in towns.values())
        with self._lock:
            for char in list(self._characters.values()):
                found = [town for town, ids in towns.items() if ids is not None and char.char_id in ids]
                if not found:
                    in_game = False if everyone_answered else None
                    self._characters[char.char_id] = replace(char, in_game=in_game)
                    continue
                # In two towns when one of the answers is from before a move. The next look settles it.
                town = char.town_id if char.town_id in found else found[0]
                if town != char.town_id or char.town_seen_at is None:
                    if town != char.town_id:
                        logger.info(f"{char.label} moved from town {char.town_id} to {town}")
                    char = replace(char, town_id=town, town_seen_at=utcnow())
                    self._unsaved.characters.add(char.char_id)
                self._characters[char.char_id] = replace(char, in_game=True)

    # The database

    async def load(self) -> None:
        """Load the saved accounts and characters."""
        async with self._session() as session:
            accounts = {
                row.twitch_id: HelperAccount(row.twitch_id, row.login, bool(row.never_random))
                for row in await load_helper_accounts(session)
            }
            characters = {
                row.char_id: HelperCharacter(
                    char_id=row.char_id, twitch_id=row.twitch_id, login=accounts[row.twitch_id].login,
                    index=row.char_index, town_id=row.town_id, town_seen_at=row.town_seen_at,
                )
                for row in await load_helper_characters(session) if row.twitch_id in accounts
            }
        with self._lock:
            self._accounts = accounts
            self._characters = characters
            self.loaded = True
        logger.info(f"Loaded {len(accounts)} helper accounts with {len(characters)} characters")

    async def save(self) -> None:
        """Write what has changed since the last save. If that fails, the next save tries again."""
        with self._lock:
            changes, self._unsaved = self._unsaved, _Changes()
            if not changes:
                return
            rows = [
                _character_row(self._characters[char_id])
                for char_id in changes.characters if char_id in self._characters
            ]
            logins = {i: self._accounts[i].login for i in changes.logins if i in self._accounts}
        try:
            async with self._session() as session:
                await save_helper_characters(session, rows)
                await delete_helper_characters(session, changes.dropped)
                for twitch_id, login in logins.items():
                    await rename_helper_account(session, twitch_id, login)
        except BaseException:
            with self._lock:
                self._unsaved.characters |= changes.characters
                self._unsaved.dropped |= changes.dropped - self._characters.keys()
                self._unsaved.logins |= changes.logins
            raise

    async def add_account(
        self, account: HelperAccount, characters: Iterable[HelperCharacter], *, mark: int, added_by: str | None = None,
    ) -> None:
        """Save a new account with the characters just read from RavenNest."""
        characters = [replace(c, town_id=None, town_seen_at=None, in_game=None) for c in characters]
        async with self._session() as session:
            await session.merge(HelperAccountRow(
                twitch_id=account.twitch_id, login=account.login, never_random=account.never_random,
                added_by=added_by, added_at=utcnow(),
            ))
            await session.flush()
            await save_helper_characters(session, [_character_row(c) for c in characters])
        with self._lock:
            self._accounts[account.twitch_id] = account
            self.apply_read(account.twitch_id, characters, mark=mark, complete=False)
        logger.info(f"{added_by} added helper account {account.login} (id {account.twitch_id})")

    async def remove_account(self, twitch_id: str, *, by: str | None = None) -> HelperAccount | None:
        """Forget an account and its characters. Returns it, or None if it isn't one."""
        account = self._accounts.get(twitch_id)
        if account is None:
            return None
        async with self._session() as session:
            await delete_helper_account(session, twitch_id)
        with self._lock:
            self._accounts.pop(twitch_id, None)
            self._forget([c.char_id for c in self.characters(twitch_id=twitch_id)])
        logger.info(f"{by} removed helper account {account.login} (id {twitch_id})")
        return account


def _character_row(char: HelperCharacter) -> HelperCharacterRow:
    return HelperCharacterRow(
        char_id=char.char_id, twitch_id=char.twitch_id, char_index=char.index,
        town_id=char.town_id, town_seen_at=char.town_seen_at,
    )
