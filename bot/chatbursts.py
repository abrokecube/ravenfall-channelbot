"""Combine bursts of similar game messages into one chat line.

The game sends some messages once per player, many at the same moment: a pet egg
for everyone on a play streak at the day's rollover, an achievement for every
raider when a raid ends, the item drops after a dungeon, ferry arrivals. Each
burst is held for a moment (`QUIET_SECONDS` after its last message, at most
`MAX_HOLD_SECONDS` after its first) and goes out as one line from the bot. When
that line wouldn't fit in one chat message, a short summary goes out with a
link to a Markdown paste of the whole thing.

Item drops take much longer. With the game's default "One item per message"
style each item is a message, and they reach the bot about 150 ms apart: a
dungeon's 186 drops took 25 s on 2026-12-04, with a 10 s stall in the middle.
The dungeon or raid victory line says how many drops are coming (one per player
per item, as the game counts them), so a burst with that line goes out as soon
as that many have arrived, and otherwise after `DROP_QUIET_WITH_HEADER` seconds
of quiet. Drops without the line (tower chests, hero waves) wait for
`DROP_QUIET_SECONDS` of quiet. A new victory line always starts a new burst.

Treasure (`treasure_dig_item`, one message per player, after the pirates are
held or a treasure map is dug up) also waits for `DROP_QUIET_SECONDS` of quiet,
since the pirates' victory line comes about half a second before the items.
That line starts a new burst the same way.

Messages with their own group are in `GROUP_OF_KEY`. Any other announcement
(a message to no player) that comes 3 times within `REPEAT_WINDOW` seconds is
held from the 3rd on, and those are combined the same way.

Player names in chat lines go through `unping`, except in ferry arrivals, which
ping each player as `@name`. The pastes keep names as they are.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Awaitable, Callable, Dict, List, Optional

from utils import utils
from utils.markdown import md_cell, md_table
from utils.strutils import split_by_utf16_bytes
from utils.utils import unping

logger = logging.getLogger(__name__)

CHAT_LIMIT = 500  # UTF-16 code units in one Twitch message
QUIET_SECONDS = 0.5  # the game sends drop messages 100 ms apart
MAX_HOLD_SECONDS = 3.0
REPEAT_WINDOW = 2.0
REPEAT_THRESHOLD = 3  # an announcement's 3rd copy in the window starts holding
DROP_QUIET_SECONDS = 3.0
DROP_QUIET_WITH_HEADER = 15.0  # longer than the stall seen when a dungeon ends
DROP_MAX_HOLD_SECONDS = 120.0

# Arguments that hold player names, unpinged in the bot's own chat lines.
NAME_ARGS = frozenset((
    "player", "playerName", "playerNames", "user", "userName", "username",
    "hero", "winner", "captainName", "helper", "helpers", "top",
))

EGGS, ACHIEVEMENTS, PETS, TITLES, ARRIVALS, DROPS, TREASURE = (
    "eggs", "achievements", "pets", "titles", "arrivals", "drops", "treasure")

GROUP_OF_KEY: Dict[str, str] = {
    "pet_streak_egg": EGGS,
    "pet_egg_found": EGGS,
    "pet_nest_egg": EGGS,
    "stream_quest_egg": EGGS,
    "achievement": ACHIEVEMENTS,
    "achievement_secret": ACHIEVEMENTS,
    "pet_hatched": PETS,
    "pet_evolved": PETS,
    "pet_tamed": PETS,
    "hero_title": TITLES,
    "ferry_arrived": ARRIVALS,
    "item_drops": DROPS,
    "item_drop_you_found": DROPS,
    "dungeon_finished_with_treasure": DROPS,
    "raid_finished_with_treasure": DROPS,
    "treasure_dig_item": TREASURE,
    "pirates_held": TREASURE,
}

DROP_HEADER_KEYS = frozenset(("dungeon_finished_with_treasure", "raid_finished_with_treasure"))
TREASURE_HEADER_KEYS = frozenset(("pirates_held",))
# A header starts a new burst of its group.
HEADER_KEYS = {DROPS: DROP_HEADER_KEYS, TREASURE: TREASURE_HEADER_KEYS}
REPEAT_PREFIX = "repeat:"

_FOUND_BY = re.compile(r"(.+?) was found by (.+?)\.(?=\s|$)")
_NAME_SPLIT = re.compile(r",\s*|\s+and\s+")


@dataclass
class BurstEntry:
    key: str
    args: Dict[str, object]  # named arguments, as the game sent them
    text: str  # the message as it would go out alone, names unpinged
    recipient: str = ""  # the player a reply is for; empty for announcements
    raw: str = ""  # the game's text, for messages that come with no arguments (item drops)
    at: float = field(default_factory=time.monotonic)  # when the bot got it


@dataclass
class Combined:
    line: str  # the whole burst in one line, if it fits
    summary: str  # a short line the paste link goes after
    paste_title: str
    paste: str  # Markdown


@dataclass
class _Burst:
    entries: List[BurstEntry] = field(default_factory=list)
    first: float = 0.0
    last: float = 0.0
    task: Optional[asyncio.Task] = None
    expected: Optional[int] = None  # drops the victory line announced
    count: int = 0  # drops so far
    ready: asyncio.Event = field(default_factory=asyncio.Event)


def chat_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def fits(text: str) -> bool:
    return chat_length(text) <= CHAT_LIMIT


def join_names(names: List[str], ping: bool = False) -> str:
    shown = [n if ping else unping(n) for n in names]
    return utils.strjoin(", ", *shown, before_end=" and ")


_cell = md_cell
table = md_table


def _arg(entry: BurstEntry, name: str) -> str:
    value = entry.args.get(name)
    return "" if value is None else str(value)


def _player(entry: BurstEntry) -> str:
    return _arg(entry, "player") or entry.recipient


def _plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


# --- [ group formatters ] ---------------------------------------------------

def _egg_source(entry: BurstEntry) -> str:
    match entry.key:
        case "pet_streak_egg":
            return f"{_arg(entry, 'days')} days in a row"
        case "pet_nest_egg":
            return "Nest Finder"
        case "stream_quest_egg":
            return "top stream quest helper"
        case _:
            return "found"


def format_eggs(entries: List[BurstEntry]) -> Combined:
    by_source: Dict[str, List[BurstEntry]] = defaultdict(list)
    for e in entries:
        by_source[_egg_source(e)].append(e)
    clauses = []
    for source, group in by_source.items():
        finds = ", ".join(f"{unping(_player(e))} ({_arg(e, 'egg')})" for e in group)
        clauses.append(finds if source == "found" else f"{source}: {finds}")
    hatch = "!pets hatch puts them in the stable to warm."
    players = len({_player(e) for e in entries})
    if len(entries) == players:
        egg_summary = "1 player found a pet egg." if players == 1 else f"{players:,} players found pet eggs."
    else:
        egg_summary = f"{_plural(len(entries), 'pet egg', 'pet eggs')} found by {_plural(players, 'player', 'players')}."
    return Combined(
        line=f"Pet eggs! {'; '.join(clauses)}. {hatch}",
        summary=f"{_plural(players, 'player', 'players')} found pet eggs! {hatch} Full list:",
        paste_title="Pet eggs",
        paste=f"{egg_summary} {hatch}\n\n"
              + table(["Player", "Egg", "How"], [[_player(e), _arg(e, "egg"), _egg_source(e)] for e in entries]),
    )


def _achievement_name(entry: BurstEntry) -> str:
    if entry.key == "achievement_secret":
        return f"secret achievement {_arg(entry, 'achievement')}"
    return f"{_arg(entry, 'achievement')} ({_arg(entry, 'medal')})"


def format_achievements(entries: List[BurstEntry]) -> Combined:
    by_kind: Dict[tuple, List[str]] = defaultdict(list)
    for e in entries:
        by_kind[(_achievement_name(e), _arg(e, "title"))].append(_player(e))
    clauses = []
    for (name, title), players in by_kind.items():
        title_part = f', title "{title}"' if title else ""
        clauses.append(f"{name}{title_part}: {join_names(players)}")
    players = len({_player(e) for e in entries})
    rows = [[_player(e), _arg(e, "achievement"),
             "secret" if e.key == "achievement_secret" else _arg(e, "medal"), _arg(e, "title")] for e in entries]
    if len(entries) == players:
        ach_summary = (
            "1 player unlocked an achievement!"
            if players == 1
            else f"{players:,} players unlocked achievements!"
        )
    else:
        ach_summary = f"{_plural(len(entries), 'achievement', 'achievements')} unlocked by {_plural(players, 'player', 'players')}!"
    return Combined(
        line=f"Achievements! {'; '.join(clauses)}. Wear new titles with !title.",
        summary=f"{ach_summary} Wear new titles with !title. Full list:",
        paste_title="Achievements",
        paste="Wear new titles with !title.\n\n" + table(["Player", "Achievement", "Medal", "Title"], rows),
    )


def _pet_change(entry: BurstEntry) -> tuple[str, str]:
    match entry.key:
        case "pet_hatched":
            return "hatched", f"{_arg(entry, 'egg')} → {_arg(entry, 'kind')}"
        case "pet_evolved":
            return "evolved", f"{_arg(entry, 'old')} → {_arg(entry, 'new')}"
        case _:
            return "tamed", _arg(entry, "kind")


def format_pets(entries: List[BurstEntry]) -> Combined:
    by_what: Dict[str, List[str]] = defaultdict(list)
    rows = []
    for e in entries:
        what, pet = _pet_change(e)
        by_what[what].append(f"{unping(_player(e))} ({pet})")
        rows.append([_player(e), what, pet])
    clauses = [f"{what}: {', '.join(items)}" for what, items in by_what.items()]
    actions = utils.strjoin(", ", *by_what.keys(), before_end=" and ")
    return Combined(
        line=f"Battle pets! {'; '.join(clauses)}.",
        summary=f"{_plural(len(entries), 'battle pet', 'battle pets')} {actions}! Full list:",
        paste_title="Battle pets",
        paste=table(["Player", "What", "Pet"], rows),
    )


def format_titles(entries: List[BurstEntry]) -> Combined:
    by_player: Dict[str, List[str]] = defaultdict(list)
    for e in entries:
        by_player[_player(e)].append(f'"{_arg(e, "title")}"')
    clauses = [f"{unping(p)}: {utils.strjoin(', ', *titles, before_end=' and ')}" for p, titles in by_player.items()]
    return Combined(
        line=f"New titles! {'; '.join(clauses)}. Wear them with !title.",
        summary=f"{_plural(len(entries), 'new title', 'new titles')} unlocked! Wear them with !title. Full list:",
        paste_title="New titles",
        paste="Wear them with !title.\n\n" + table(["Player", "Title"], [[_player(e), _arg(e, "title")] for e in entries]),
    )


def format_arrivals(entries: List[BurstEntry]) -> Combined:
    by_island: Dict[str, List[str]] = defaultdict(list)
    for e in entries:
        by_island[_arg(e, "islandName")].append(e.recipient)
    # Arrivals ping their players, so each knows the ferry dropped them off.
    clauses = [
        f"{join_names(['@' + p for p in players], ping=True)} "
        f"{'has' if len(players) == 1 else 'have'} arrived at {island}"
        for island, players in by_island.items()
    ]
    islands = ", ".join(by_island)
    return Combined(
        line="; ".join(clauses) + ".",
        summary=f"{_plural(len(entries), 'player has', 'players have')} arrived at {islands}. Full list:",
        paste_title="Ferry arrivals",
        paste=table(["Island", "Players"], [[i, ", ".join(p)] for i, p in by_island.items()]),
    )


def drop_count(entry: BurstEntry) -> int:
    """How many drops a message lists, counted as the game counts them: one per player per item."""
    return sum(len(players) for players in parse_drops([entry]).values())


def announced_drops(entry: BurstEntry) -> Optional[int]:
    try:
        return int(str(entry.args.get("itemCount", "")).replace(",", ""))
    except ValueError:
        return None


def parse_drops(entries: List[BurstEntry]) -> Dict[str, List[str]]:
    """Item name -> the players who found it, in the order the game listed them."""
    drops: Dict[str, List[str]] = {}
    for e in entries:
        if e.key == "item_drop_you_found":
            drops.setdefault(_arg(e, "item"), []).append(_arg(e, "player"))
        elif e.key == "item_drops":
            for mo in _FOUND_BY.finditer(e.raw):
                names = [n for n in _NAME_SPLIT.split(mo.group(2).strip()) if n]
                drops.setdefault(mo.group(1).strip(), []).extend(names)
    return drops


def format_drops(entries: List[BurstEntry]) -> Combined:
    header = next((e.text for e in entries if e.key in DROP_HEADER_KEYS), "")
    return _format_found(header, parse_drops(entries), "Item drops")


def format_treasure(entries: List[BurstEntry]) -> Combined:
    """The pirates' victory line, or none, with everyone's treasure in one line."""
    header = next((e.text for e in entries if e.key in TREASURE_HEADER_KEYS), "")
    finds: Dict[str, List[str]] = {}
    for e in entries:
        if e.key == "treasure_dig_item":
            finds.setdefault(_arg(e, "item"), []).append(_arg(e, "player"))
    return _format_found(header, finds, "Treasure",
                         lead=lambda players: f"Treasure for {_plural(players, 'player', 'players')}!")


def _format_found(header: str, drops: Dict[str, List[str]], title: str,
                  lead: Optional[Callable[[int], str]] = None) -> Combined:
    """Items found by players (item -> players), after the event's own line if there is one."""
    if not drops:
        return Combined(line=header, summary=header, paste_title=title, paste=header)
    found = ", ".join(f"{item} ({join_names(players)})" for item, players in drops.items())
    by_player: Dict[str, List[str]] = defaultdict(list)
    for item, players in drops.items():
        for p in players:
            by_player[p].append(item)
    items = sum(len(p) for p in drops.values())
    if header or lead is None:
        lead = header or f"Item drops for {_plural(len(by_player), 'player', 'players')}!"
    else:
        lead = lead(len(by_player))
    if items == 1 and len(by_player) == 1:
        drop_summary = "1 item dropped."
    else:
        drop_summary = f"{_plural(items, 'item', 'items')} dropped across {_plural(len(by_player), 'player', 'players')}."
    paste = [drop_summary, ""]
    if header:
        paste[0:0] = [header, ""]
    paste += ["## By item", "", table(["Item", "Count", "Found by"],
                                      [[i, len(p), ", ".join(p)] for i, p in drops.items()])]
    paste += ["", "## By player", "", table(["Player", "Items"],
                                            [[p, ", ".join(i)] for p, i in sorted(by_player.items(), key=lambda x: x[0].lower())])]
    return Combined(
        line=f"{lead} Found: {found}.",
        summary=f"{lead} Full list:",
        paste_title=title,
        paste="\n".join(paste),
    )


def format_repeats(entries: List[BurstEntry]) -> Combined:
    texts = [e.text for e in entries]
    distinct = list(dict.fromkeys(texts))
    if len(distinct) == 1:
        line = f"{distinct[0]} (×{len(texts)})"
    else:
        line = " ✦ ".join(distinct)
    more = f"✦ +{len(texts) - 1} more:"
    first = texts[0]
    # leave room for the link (about 60) after the summary
    while first and chat_length(f"{first}… {more}") > CHAT_LIMIT - 70:
        first = first[:-20]
    summary = f"{first if first == texts[0] else first.rstrip() + '…'} {more}"
    return Combined(
        line=line,
        summary=summary,
        paste_title="Game messages",
        paste="\n".join(f"- {_cell(t)}" for t in texts),
    )


FORMATTERS: Dict[str, Callable[[List[BurstEntry]], Combined]] = {
    EGGS: format_eggs,
    ACHIEVEMENTS: format_achievements,
    PETS: format_pets,
    TITLES: format_titles,
    ARRIVALS: format_arrivals,
    DROPS: format_drops,
    TREASURE: format_treasure,
}

# Groups whose lone message goes out as it is, instead of through the formatter.
PASSTHROUGH_ALONE = frozenset((EGGS, ACHIEVEMENTS, PETS, TITLES, TREASURE))


class ChatBursts:
    """Holds a town's bursts of similar game messages and sends each one combined."""

    def __init__(
        self,
        send: Callable[[str], Awaitable[object]],
        town: str = "",
        quiet: float = QUIET_SECONDS,
        max_hold: float = MAX_HOLD_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        drop_quiet: float = DROP_QUIET_SECONDS,
        drop_quiet_with_header: float = DROP_QUIET_WITH_HEADER,
        drop_max_hold: float = DROP_MAX_HOLD_SECONDS,
        on_drops: Optional[Callable[[List[BurstEntry]], None]] = None,
    ):
        self.send = send
        # Called once with each drop burst, before it goes to chat, even when its line is silenced
        # (the loot log, bot/lootlog.py). It must not block.
        self.on_drops = on_drops
        self.town = town
        self.quiet = quiet
        self.max_hold = max_hold
        self.drop_quiet = drop_quiet
        self.drop_quiet_with_header = drop_quiet_with_header
        self.drop_max_hold = drop_max_hold
        self.clock = clock
        self.bursts: Dict[str, _Burst] = {}
        self.recent: Dict[str, deque] = defaultdict(deque)

    def group_for(self, key: str, announcement: bool) -> Optional[str]:
        """The group a message joins, or None to send it on as usual.

        An announcement with no group of its own is counted, and joins a repeat
        group from its `REPEAT_THRESHOLD`th copy within `REPEAT_WINDOW` seconds.
        """
        if not key:
            return None
        if key in GROUP_OF_KEY:
            return GROUP_OF_KEY[key]
        if not announcement:
            return None
        now = self.clock()
        times = self.recent[key]
        times.append(now)
        while times and now - times[0] > REPEAT_WINDOW:
            times.popleft()
        group = REPEAT_PREFIX + key
        if len(times) >= REPEAT_THRESHOLD or group in self.bursts:
            return group
        return None

    def add(self, group: str, entry: BurstEntry):
        now = self.clock()
        burst = self.bursts.get(group)
        if burst is not None and entry.key in HEADER_KEYS.get(group, ()):
            # another dungeon, raid or pirate raid: what is held belongs to the one before
            del self.bursts[group]
            burst.ready.set()
            burst = None
        if burst is None:
            burst = self.bursts[group] = _Burst(first=now)
            burst.task = asyncio.create_task(self._hold(group, burst))
        burst.entries.append(entry)
        burst.last = now
        if group == DROPS:
            if entry.key in DROP_HEADER_KEYS:
                burst.expected = announced_drops(entry)
            else:
                burst.count += drop_count(entry)
            if burst.expected is not None and burst.count >= burst.expected:
                burst.ready.set()

    def _timing(self, group: str, burst: _Burst) -> tuple[float, float]:
        """How long a burst waits after its last message, and at most after its first."""
        if group == TREASURE:
            return self.drop_quiet, self.drop_max_hold
        if group != DROPS:
            return self.quiet, self.max_hold
        if burst.expected is not None:
            return self.drop_quiet_with_header, self.drop_max_hold
        return self.drop_quiet, self.drop_max_hold

    async def _hold(self, group: str, burst: _Burst):
        try:
            while not burst.ready.is_set():
                quiet, max_hold = self._timing(group, burst)
                deadline = min(burst.last + quiet, burst.first + max_hold)
                wait = deadline - self.clock()
                if wait <= 0:
                    break
                try:
                    await asyncio.wait_for(burst.ready.wait(), wait)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            if self.bursts.get(group) is burst:
                del self.bursts[group]
            raise
        if self.bursts.get(group) is burst:
            del self.bursts[group]
        try:
            await self.send_burst(group, burst.entries)
        except Exception:
            logger.exception(f"{self.town}: could not send the {group} burst")

    async def flush(self):
        """Send everything held now (for tests and shutdown)."""
        bursts, self.bursts = self.bursts, {}
        for group, burst in bursts.items():
            if burst.task is not None:
                burst.task.cancel()
            await self.send_burst(group, burst.entries)

    def cancel(self):
        for burst in self.bursts.values():
            if burst.task is not None:
                burst.task.cancel()
        self.bursts = {}

    def combine(self, group: str, entries: List[BurstEntry]) -> Combined:
        if group.startswith(REPEAT_PREFIX):
            return format_repeats(entries)
        return FORMATTERS[group](entries)

    async def send_burst(self, group: str, entries: List[BurstEntry]):
        if not entries:
            return
        if group == DROPS and self.on_drops is not None:
            try:
                self.on_drops(entries)
            except Exception:
                logger.exception(f"{self.town}: could not record the item drops")
        if len(entries) == 1 and (group in PASSTHROUGH_ALONE or group.startswith(REPEAT_PREFIX)):
            await self._send_lines(entries[0].text)
            return
        combined = self.combine(group, entries)
        if not combined.line:
            return
        if fits(combined.line):
            await self.send(combined.line)
            return
        when = datetime.now(timezone.utc).strftime("%d %B %Y %H:%M UTC")
        title = f"{combined.paste_title} · {self.town} · {when}" if self.town else f"{combined.paste_title} · {when}"
        url = None
        try:
            url = await utils.upload_to_bin(f"# {title}\n\n{combined.paste}\n", markdown=True, title=title)
        except Exception:
            logger.exception(f"{self.town}: could not upload the {group} paste")
        if url and fits(f"{combined.summary} {url}"):
            await self.send(f"{combined.summary} {url}")
            return
        await self._send_lines(combined.line)

    async def _send_lines(self, text: str):
        for part in split_by_utf16_bytes(text, CHAT_LIMIT):
            if part:
                await self.send(part)
