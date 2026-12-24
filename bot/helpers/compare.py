"""Compares the helper registry with ravenfall-multichat, to see that it can take over.

Both read RavenNest at different moments, so counts may differ a little and a difference
only counts once two comparisons in a row have it. Each is logged once when it's found and
once when it's gone (`helpers.log`), with a summary every hour. `!helper list` shows the
current ones. This goes away with multichat (docs/multichat-retirement-plan.md, phase 6).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Callable

from bot import multichat_command

from .refresh import town_desyncs
from .registry import HelperCharacter, HelperRegistry, StockUnknown

logger = logging.getLogger(__name__)

INTERVAL_S = 300.0
CONFIRM_RUNS = 2
SUMMARY_INTERVAL_S = 3600.0
LINES_PER_RUN = 20

# Characters either side read longer ago than this aren't compared
MAX_AGE_S = 300.0
ITEM_TOLERANCE = (200, 0.01)  # the larger of an amount and a share of the count
COIN_TOLERANCE = (5000, 0.01)
DESYNC_TOLERANCE_S = 5.0


class MultichatUnavailable(Exception):
    """multichat didn't give a usable answer."""


@dataclass(frozen=True)
class Comparison:
    at: float
    characters: int  # how many both sides had a recent read of
    differences: tuple[str, ...]  # the ones seen often enough to count


def _close(a: float, b: float, tolerance: tuple[float, float]) -> bool:
    return abs(a - b) <= max(tolerance[0], tolerance[1] * max(abs(a), abs(b)))


def _newest_by_id(entries: Iterable[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """multichat's characters by id. It keeps an old entry after an account is renamed."""
    found: dict[str, Mapping[str, Any]] = {}
    for entry in entries:
        char_id = str(entry["id"]).lower()
        if char_id not in found or entry["last_update_time"] > found[char_id]["last_update_time"]:
            found[char_id] = entry
    return found


def compare_characters(
    ours: Iterable[HelperCharacter], theirs: Iterable[Mapping[str, Any]], now: float,
    town_names: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, str]]:
    """Compares who the characters are, their towns and their item counts.

    Args:
        theirs: `get_char_info`'s `data`.
        town_names: Towns' names by channel id, for the texts.

    Returns:
        How many characters could be compared in full, and the differences: a key that stays
        the same while the numbers in it change, and the text.
    """
    town_names = town_names or {}
    mine = {c.char_id: c for c in ours}
    multichat = _newest_by_id(theirs)
    compared = 0
    differences: dict[str, str] = {}
    for char_id in mine.keys() | multichat.keys():
        char, entry = mine.get(char_id), multichat.get(char_id)
        if char is None:
            if now - entry["last_update_time"] <= MAX_AGE_S:
                differences[f"only multichat {char_id}"] = (
                    f"{entry['user_name']} #{entry['index']} is only in multichat"
                )
            continue
        if entry is None:
            differences[f"only registry {char_id}"] = f"{char.label} is only in the registry"
            continue
        if char.town_id != entry["channel_id"]:
            differences[f"town {char_id}"] = (
                f"{char.label}: in {town_names.get(char.town_id, char.town_id)}, "
                f"multichat says {town_names.get(entry['channel_id'], entry['channel_id'])}"
            )
        if char.read_at is None or now - char.read_at > MAX_AGE_S:
            if now - entry["last_update_time"] <= MAX_AGE_S:
                differences[f"old {char_id}"] = f"{char.label}: only multichat has read it lately"
            continue
        if now - entry["last_update_time"] > MAX_AGE_S:
            continue
        compared += 1
        if not _close(char.item_count, entry["total_item_count"], ITEM_TOLERANCE):
            differences[f"items {char_id}"] = (
                f"{char.label}: {char.item_count:,} items, multichat says {entry['total_item_count']:,}"
            )
    return compared, differences


def _data(response: Mapping[str, Any], what: str) -> Any:
    if response.get("status") != 200 or response.get("data") is None:
        raise MultichatUnavailable(f"{what}: {response.get('error') or response.get('status')}")
    return response["data"]


class MultichatComparison:
    """Runs the comparison for as long as the bot does. Call `start` from the main loop.

    Args:
        town_names: Returns the towns' names by channel id.
        client: The functions of `bot/multichat_command.py` (tests replace it).
    """

    def __init__(
        self, registry: HelperRegistry, town_names: Callable[[], Mapping[str, str]] = dict, *,
        client: Any = multichat_command, clock: Callable[[], float] = time.time,
    ):
        self.registry = registry
        self.town_names = town_names
        self.client = client
        self.clock = clock
        self.last: Comparison | None = None
        self._runs: dict[str, int] = {}  # difference -> comparisons in a row that had it
        self._texts: dict[str, str] = {}
        self._reported: set[str] = set()
        self._summary_at: float | None = None
        self._unavailable = False
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="helper-comparison")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(INTERVAL_S)
            try:
                await self.compare()
            except Exception:
                logger.exception("Comparing the helper accounts with multichat failed")

    async def compare(self) -> Comparison | None:
        """Compare once and log what's new. None if there's nothing to compare yet."""
        if self.registry.last_round_at is None:
            return None
        try:
            compared, differences = await self._find_differences()
        except MultichatUnavailable as e:
            if not self._unavailable:
                logger.warning(f"Can't compare the helper accounts, multichat isn't answering: {e}")
            self._unavailable = True
            return None
        self._unavailable = False
        self._note(differences)
        self.last = Comparison(
            at=self.clock(), characters=compared,
            differences=tuple(self._texts[key] for key in sorted(self._reported)),
        )
        if self._summary_at is None or self.last.at - self._summary_at >= SUMMARY_INTERVAL_S:
            self._summary_at = self.last.at
            logger.info(f"Compared {compared} characters with multichat: {len(self._reported)} differences")
        return self.last

    def _note(self, differences: dict[str, str]) -> None:
        """Logs the differences that have lasted, and those that are gone."""
        self._runs = {key: self._runs.get(key, 0) + 1 for key in differences}
        self._texts.update(differences)
        new = [k for k, runs in self._runs.items() if runs >= CONFIRM_RUNS and k not in self._reported]
        gone = [k for k in self._reported if k not in differences]
        lines = [f"Differs from multichat: {self._texts[k]}" for k in sorted(new)]
        lines += [f"No longer differs from multichat: {self._texts[k]}" for k in sorted(gone)]
        for line in lines[:LINES_PER_RUN]:
            logger.info(line)
        if len(lines) > LINES_PER_RUN:
            logger.info(f"And {len(lines) - LINES_PER_RUN} more changes, see !helper list")
        self._reported.update(new)
        self._reported.difference_update(gone)
        self._texts = {k: self._texts[k] for k in differences}

    async def _find_differences(self) -> tuple[int, dict[str, str]]:
        entries = _data(await self.client.get_char_info(), "characters")
        now = self.clock()
        characters = self.registry.characters()
        compared, differences = compare_characters(characters, entries, now, self.town_names())
        towns = {c.town_id for c in characters if c.town_id} | {e["channel_id"] for e in entries if e["channel_id"]}
        for town in sorted(towns):
            differences |= await self._compare_town(town)
        differences |= await self._compare_desync(now)
        return compared, differences

    async def _compare_town(self, town: str) -> dict[str, str]:
        """Compares a town's scrolls, which have to be the same, and its coins."""
        scrolls, coins = await asyncio.gather(
            self.client.get_scroll_counts(town), self.client.get_char_coins(town),
        )
        scrolls = _data(scrolls, "scrolls").get("channel") or {}
        coins = sum({c["twitch_id"]: c["coins"] for c in _data(coins, "coins")}.values())
        try:
            stock = self.registry.town_stock(town)
        except StockUnknown as e:
            return {f"stock {town}": f"{self.town_names().get(town, town)}: stock unknown ({e})"}
        where = self.town_names().get(town, town)
        differences = {}
        for name, count in stock.scrolls.items():
            if count != scrolls.get(name, 0):
                differences[f"scrolls {town} {name}"] = (
                    f"{where}: {count:,} {name}, multichat says {scrolls.get(name, 0):,}"
                )
        if not _close(stock.coins, coins, COIN_TOLERANCE):
            differences[f"coins {town}"] = f"{where}: {stock.coins:,} coins, multichat says {coins:,}"
        return differences

    async def _compare_desync(self, now: float) -> dict[str, str]:
        data = _data(await self.client.get_desync_info(), "desync")
        if now - data["last_updated"] > MAX_AGE_S:
            return {}
        differences = {}
        for town, seconds in town_desyncs(self.registry.characters(), now).items():
            theirs = data["towns"].get(town)
            if theirs is not None and abs(seconds - theirs) > DESYNC_TOLERANCE_S:
                differences[f"desync {town}"] = (
                    f"{self.town_names().get(town, town)}: {seconds:.1f} s desync, multichat says {theirs:.1f} s"
                )
        return differences
