"""Where the bot reads the helper accounts' characters, items, coins and desync from.

`manager.helper_source` is one of two sources with the same answers, chosen by HELPER_READS:
ravenfall-multichat (`MultichatSource`), or the bot's own registry (`RegistrySource`). A read
that can't be answered raises `StockUnknown`, never says 0. When multichat is gone, so is its
class (docs/multichat-retirement-plan.md, phase 6).
"""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from ravenpy import ravenpy

from bot import multichat_command

from .refresh import DESYNC_MAX_AGE_S, town_desyncs
from .registry import SCROLL_NAMES, HelperCharacter, HelperItem, HelperRegistry, StockUnknown, TownStock

logger = logging.getLogger(__name__)

# A town whose newest read is older than this has no item count. The item alert restarts a town
# whose count stays the same for 3 minutes, which an old count would.
ITEM_COUNT_MAX_AGE_S = 120.0


@dataclass(frozen=True)
class TownHelpers:
    """The helpers in a town, with their items or their coins."""

    # Everyone whose last known town it is. `read_at` is None for those that couldn't be read yet
    characters: tuple[HelperCharacter, ...]
    # Those that can send something: read, and not known to be out of the game
    senders: tuple[HelperCharacter, ...]

    @property
    def read(self) -> list[HelperCharacter]:
        return [c for c in self.characters if c.read_at is not None]

    @property
    def unread(self) -> list[str]:
        """The characters whose stock isn't known, so isn't counted."""
        return [c.label for c in self.characters if c.read_at is None]

    @property
    def item_counts(self) -> dict[str, int]:
        """Item name -> how many they have. Items the bot doesn't know are left out."""
        counts: dict[str, int] = {}
        for item in (item for c in self.read for item in c.items):
            if item.name and item.amount > 0:
                counts[item.name] = counts.get(item.name, 0) + item.amount
        return counts

    @property
    def coins(self) -> int:
        return sum(max(0, c.coins) for c in self.read)


@dataclass(frozen=True)
class ScrollCounts:
    """How many of each scroll the helpers have, by the scroll's full name (`SCROLL_NAMES`)."""

    town: Mapping[str, int]
    total: Mapping[str, int]  # in all of the helpers' towns
    # Helpers in the town, and in all towns, whose scrolls aren't in the counts
    unread: tuple[str, ...] = ()
    total_unread: tuple[str, ...] = ()

    def in_town(self, name: str) -> int:
        """The town's count of a scroll.

        Raises:
            StockUnknown: It's 0, but some helpers haven't been read, who may have some.
        """
        return self._known(self.town[name], self.unread)

    def anywhere(self, name: str) -> int:
        """The count in all towns. Raises as `in_town` does."""
        return self._known(self.total[name], self.total_unread)

    @staticmethod
    def _known(count: int, unread: tuple[str, ...]) -> int:
        if count <= 0 and unread:
            raise StockUnknown(f"{len(unread)} helpers haven't been read yet")
        return count


@dataclass(frozen=True)
class CharacterItems:
    """How many items a character has, for the metrics."""

    char_id: str
    login: str
    town_name: str | None
    count: int


class HelperSource(ABC):
    """What the bot asks about the helpers. `name` is the HELPER_READS value."""

    name: str
    # time.time() of the newest reading in the last `town_desyncs` answer; None before one had any
    desync_read_at: float | None = None

    @abstractmethod
    async def characters(self) -> list[HelperCharacter]:
        """All helpers, with who they are and their towns. For items and coins ask for a town's.

        Raises:
            StockUnknown: It can't be told who they are.
        """

    @abstractmethod
    async def town_items(self, town_id: str) -> TownHelpers:
        """The helpers in a town with their items, not the equipped ones. Raises `StockUnknown`."""

    @abstractmethod
    async def town_coins(self, town_id: str) -> TownHelpers:
        """The helpers in a town with their coins. Raises `StockUnknown`."""

    @abstractmethod
    async def town_stock(self, town_id: str) -> TownStock:
        """The items and coins in a town added up. Raises `StockUnknown`."""

    @abstractmethod
    async def scroll_counts(self, town_id: str) -> ScrollCounts:
        """The scrolls in a town and in all of them. Raises `StockUnknown`."""

    @abstractmethod
    async def town_desyncs(self) -> dict[str, float]:
        """Each town's desync in seconds, by channel id. Towns without a recent one are left out."""

    @abstractmethod
    async def item_counts(self) -> dict[str, int]:
        """How many items the helpers in each town have, by channel id. Unknown ones are left out."""

    @abstractmethod
    async def character_item_counts(self) -> list[CharacterItems]:
        """How many items each helper has. Raises `StockUnknown`."""

    @abstractmethod
    async def track_item_use(self, char: HelperCharacter, item_id: str, amount: int) -> None:
        """Take off items a character just sent, before the next read shows it."""

    @abstractmethod
    async def track_coin_use(self, char: HelperCharacter, amount: int) -> None:
        """Take off coins a character's account just sent."""


# multichat

def _data(response: Any, what: str, kind: type) -> Any:
    """The `data` of one of `multichat_command`'s answers."""
    if not isinstance(response, dict) or response.get("status") != 200 or not isinstance(response.get("data"), kind):
        error = response.get("error") or response.get("status") if isinstance(response, dict) else response
        raise StockUnknown(f"multichat didn't give the {what}: {error}")
    return response["data"]


def _item(entry: Mapping[str, Any]) -> HelperItem:
    known = ravenpy._items_id_data.get(entry.get("id"))
    return HelperItem(
        item_id=entry["id"], name=known.name if known else "", amount=int(entry.get("amount") or 0),
        soulbound=bool(entry.get("soulbound")),
        enchantments=tuple((e["stat"], e["percentage"]) for e in entry.get("enchantments") or ()),
    )


class MultichatSource(HelperSource):
    """Asks ravenfall-multichat each time.

    It doesn't say which characters are in the game, and lists an account's coins with each of
    its characters. Uses are told to the registry too when it's on, or it would show them as
    differences.

    Args:
        client: The functions of `bot/multichat_command.py` (tests replace it).
    """

    name = "multichat"

    def __init__(self, registry: HelperRegistry | None = None, *, client: Any = multichat_command):
        self.registry = registry
        self.client = client

    async def characters(self) -> list[HelperCharacter]:
        entries = _data(await self.client.get_char_info(), "characters", list)
        # `read_at` stays None: their items and coins aren't in this answer
        return [
            HelperCharacter(
                char_id=str(entry.get("id") or ""), twitch_id="", login=entry["user_name"],
                index=entry["index"] if isinstance(entry.get("index"), int) else 0,
                town_id=str(entry["channel_id"]) if entry.get("channel_id") else None,
                name=entry.get("name") or "",
            )
            for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("user_name"), str) and entry["user_name"].strip()
        ]

    @staticmethod
    def _town(town_id: str, entries: Iterable[Mapping[str, Any]]) -> TownHelpers:
        now = time.time()
        characters = tuple(
            HelperCharacter(
                char_id="", twitch_id=str(entry.get("twitch_id") or ""), login=str(entry.get("user_name") or ""),
                index=entry.get("char_index") or 0, town_id=town_id, read_at=now,
                items=tuple(_item(i) for i in entry.get("items") or () if not i.get("equipped")),
                coins=int(entry.get("coins") or 0),
            )
            for entry in entries
        )
        return TownHelpers(characters, senders=characters)

    async def town_items(self, town_id: str) -> TownHelpers:
        return self._town(town_id, _data(await self.client.get_char_items(town_id), "items", list))

    async def town_coins(self, town_id: str) -> TownHelpers:
        return self._town(town_id, _data(await self.client.get_char_coins(town_id), "coins", list))

    async def town_stock(self, town_id: str) -> TownStock:
        here = await self.town_items(town_id)
        coins = await self.town_coins(town_id)
        items: dict[str, int] = {}
        names: dict[str, str] = {}
        for item in (item for c in here.characters for item in c.items if item.name):
            items[item.item_id] = items.get(item.item_id, 0) + item.amount
            names[item.item_id] = item.name
        accounts = {c.twitch_id or c.login: c.coins for c in coins.characters}
        return TownStock(items=items, names=names, coins=sum(accounts.values()), oldest_read_at=None)

    async def scroll_counts(self, town_id: str) -> ScrollCounts:
        data = _data(await self.client.get_scroll_counts(town_id), "scrolls", dict)
        if not isinstance(data.get("channel"), dict) or not isinstance(data.get("total"), dict):
            raise StockUnknown("multichat's scroll counts are incomplete")
        # A build from before v0.9.8 has no tower boss scrolls
        return ScrollCounts(
            town={name: data["channel"].get(name, 0) for name in SCROLL_NAMES},
            total={name: data["total"].get(name, 0) for name in SCROLL_NAMES},
        )

    async def town_desyncs(self) -> dict[str, float]:
        try:
            data = _data(await self.client.get_desync_info(), "desync", dict)
        except StockUnknown as e:
            logger.error(f"Failed to fetch desync info: {e}")
            return {}
        self.desync_read_at = data["last_updated"] or None
        if time.time() - data["last_updated"] > DESYNC_MAX_AGE_S:
            return {}
        return data["towns"]

    async def item_counts(self) -> dict[str, int]:
        try:
            return _data(await self.client.get_total_item_count(), "item counts", dict)["towns"]
        except StockUnknown as e:
            logger.error(f"Failed to fetch item counts: {e}")
            return {}

    async def character_item_counts(self) -> list[CharacterItems]:
        return [
            CharacterItems(entry["id"], entry["user_name"], entry["channel_name"], entry["total_item_count"])
            for entry in _data(await self.client.get_char_info(), "characters", list)
        ]

    async def track_item_use(self, char: HelperCharacter, item_id: str, amount: int) -> None:
        if self.registry is not None:
            for known in self.registry.characters(twitch_id=char.twitch_id):
                if known.index == char.index:
                    self.registry.track_item_use(known.char_id, item_id, amount)
        await self.client.track_item_use(char.login, char.index, item_id, amount)

    async def track_coin_use(self, char: HelperCharacter, amount: int) -> None:
        if self.registry is not None:
            self.registry.track_coin_use(char.twitch_id, amount)
        await self.client.track_coin_use(char.login, amount)


# The registry

def _one_per_account(characters: Iterable[HelperCharacter]) -> list[HelperCharacter]:
    """The character of each account that is most likely in the town's game, which has one at most."""
    def likely(char: HelperCharacter):
        return char.in_game is True, char.in_game is None, char.town_seen_at or datetime.min

    best: dict[str, HelperCharacter] = {}
    for char in characters:
        other = best.get(char.twitch_id)
        if other is None or likely(char) > likely(other):
            best[char.twitch_id] = char
    return list(best.values())


class RegistrySource(HelperSource):
    """Answers from the bot's own registry, without asking anyone.

    Args:
        town_names: Returns the towns' names by channel id.
    """

    name = "registry"

    def __init__(self, registry: HelperRegistry, town_names: Callable[[], Mapping[str, str]] = dict):
        self.registry = registry
        self.town_names = town_names

    async def characters(self) -> list[HelperCharacter]:
        return self.registry.known_characters()

    async def town_items(self, town_id: str) -> TownHelpers:
        here = self.registry.town_characters(town_id)
        return TownHelpers(tuple(here), senders=self._senders(here))

    async def town_coins(self, town_id: str) -> TownHelpers:
        # An account's characters share its coins, so they count once
        here = self.registry.town_characters(town_id)
        read = _one_per_account(c for c in here if c.read_at is not None)
        counted = {c.twitch_id for c in read}
        unread = _one_per_account(c for c in here if c.twitch_id not in counted)
        return TownHelpers((*read, *unread), senders=self._senders(here))

    @staticmethod
    def _senders(here: Iterable[HelperCharacter]) -> tuple[HelperCharacter, ...]:
        # A gift is sent as the account, so it comes from whichever of its characters is in the game
        return tuple(c for c in _one_per_account(here) if c.in_game is not False and c.read_at is not None)

    async def town_stock(self, town_id: str) -> TownStock:
        return self.registry.town_stock(town_id)

    async def scroll_counts(self, town_id: str) -> ScrollCounts:
        town = self.registry.town_stock(town_id)
        total = dict.fromkeys(SCROLL_NAMES, 0)
        unread = []
        for char in self.registry.characters():
            if char.town_id is None:
                continue
            if char.read_at is None:
                unread.append(char.label)
            for item in char.items:
                if item.name in total:
                    total[item.name] += item.amount
        return ScrollCounts(town=town.scrolls, total=total, unread=town.unread, total_unread=tuple(unread))

    async def town_desyncs(self) -> dict[str, float]:
        characters = self.registry.characters()
        self.desync_read_at = max(
            (c.read_at for c in characters if c.desync_s is not None and c.read_at is not None), default=None,
        )
        return town_desyncs(characters, self.registry.clock())

    async def item_counts(self) -> dict[str, int]:
        counts = {}
        for town_id in {c.town_id for c in self.registry.characters() if c.town_id is not None}:
            try:
                read = [c for c in self.registry.town_characters(town_id) if c.read_at is not None]
            except StockUnknown:
                continue
            if self.registry.clock() - max(c.read_at for c in read) <= ITEM_COUNT_MAX_AGE_S:
                counts[town_id] = sum(c.item_count for c in read)
        return counts

    async def character_item_counts(self) -> list[CharacterItems]:
        names = self.town_names()
        return [
            CharacterItems(c.char_id, c.login, names.get(c.town_id), c.item_count)
            for c in self.registry.known_characters() if c.read_at is not None
        ]

    async def track_item_use(self, char: HelperCharacter, item_id: str, amount: int) -> None:
        self.registry.track_item_use(char.char_id, item_id, amount)

    async def track_coin_use(self, char: HelperCharacter, amount: int) -> None:
        self.registry.track_coin_use(char.twitch_id, amount)
