"""The loot log: 30 days of loot for every player, as announced in chat.

The game's `!loot` (GetLoot.cs, PlayerLootManager.cs) keeps its records in memory,
only for raid and dungeon drops, and loses them when a player leaves or the game
restarts. The bot sees every loot message, so it records them here and answers
`!loot` itself (`bot/cogs/loot.py`), in the game's format.

What is recorded, and from where:

- Item drop bursts (`ChatBursts.on_drops`): one row per player per item, all
  rows of a burst sharing an `event_id`. The victory line says raid or dungeon;
  the dungeon line is also what a won v0.9.8 break posts (a game bug: it pays as
  a gate), so it takes the kind of the town's last dungeon-like event, a
  dungeon, gate or break (`RFChannel.loot_event`). Otherwise the loot
  announcement just before the burst says where it came from
  (`ANNOUNCEMENT_SOURCES`), and a burst with none is a chest.
- Messages for one player (`ONE_PLAYER_KEYS`): treasure, items found while
  training, pet eggs, quest rewards, tokens.

Loot that never reaches chat (`*_finished_disconnected`, towns whose drop
messages are off) is not recorded. Pastes and AI answers say so.

`query` and `summarize` are shared by `!loot` and the `search_loot` AI tool;
`parse_filter` reads the game's filter text (`raid`, `last dungeon`, an item
name, ` and ` / ` or `) plus this log's own source words and times.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from sqlalchemy import and_, delete, false, func, insert, or_, select

from database.models import LootRecord, User
from database.session import get_async_session
from utils.markdown import md_table
from utils.utils import unping

logger = logging.getLogger(__name__)

RETENTION = timedelta(days=30)
DEFAULT_WINDOW = timedelta(days=2)
CHAT_LIMIT = 500
MAX_REPLY_ROWS = 5000  # rows one !loot reads at most
TOOL_MAX_LIMIT = 200
TOOL_DEFAULT_LIMIT = 50
TOOL_MAX_GROUPS = 50
INSERT_BATCH = 500

# How long before a drop burst's first drop its announcement may come.
ANNOUNCEMENT_BEFORE = 15.0
# Drops of the same reward can come a moment before the announcement that names it.
ANNOUNCEMENT_AFTER = 2.0

RAID, BREAK, DUNGEON, GATE, TOWER, HERO_WAVE, PIRATES, CHEST, TREASURE, FOUND, EGG, QUEST, TOKEN = (
    "raid", "break", "dungeon", "gate", "tower", "hero wave", "pirates", "chest", "treasure",
    "found", "egg", "quest", "token",
)
SOURCES = (RAID, BREAK, DUNGEON, GATE, TOWER, HERO_WAVE, PIRATES, CHEST, TREASURE, FOUND, EGG, QUEST, TOKEN)
# Kinds of event a dungeon victory line can come from.
DUNGEON_VICTORY_SOURCES = frozenset({DUNGEON, GATE, BREAK})
# And a raid victory line (a break's since v0.9.8.4a).
RAID_VICTORY_SOURCES = frozenset({RAID, BREAK})

# How each source reads in a reply: "Dragon Sword - from raid 1d 3h ago."
ORIGIN = {s: f"from {s}" for s in SOURCES}
ORIGIN[FOUND] = "found"
ORIGIN[TOKEN] = "rewarded"

# Filter words for each source. The game's `dungeon` covers every dungeon, gates
# included, and `raid` every raid, breaks included.
SOURCE_WORDS: dict[str, frozenset[str]] = {
    "raid": frozenset({RAID, BREAK}), "raids": frozenset({RAID, BREAK}),
    "break": frozenset({BREAK}), "breaks": frozenset({BREAK}),
    "dungeon": frozenset({DUNGEON, GATE}), "dungeons": frozenset({DUNGEON, GATE}),
    "gate": frozenset({GATE}), "gates": frozenset({GATE}),
    "tower": frozenset({TOWER}),
    "hero wave": frozenset({HERO_WAVE}), "hero waves": frozenset({HERO_WAVE}),
    "hero": frozenset({HERO_WAVE}), "wave": frozenset({HERO_WAVE}), "waves": frozenset({HERO_WAVE}),
    "pirates": frozenset({PIRATES}), "pirate": frozenset({PIRATES}),
    "chest": frozenset({CHEST}), "chests": frozenset({CHEST}),
    "treasure": frozenset({TREASURE}),
    "found": frozenset({FOUND}),
    "egg": frozenset({EGG}), "eggs": frozenset({EGG}),
    "quest": frozenset({QUEST}), "quests": frozenset({QUEST}),
    "token": frozenset({TOKEN}), "tokens": frozenset({TOKEN}),
}

# Loot announcements that say where the next drop burst came from.
ANNOUNCEMENT_SOURCES: dict[str, str] = {
    "tower_cleared": TOWER, "tower_cleared_first": TOWER, "tower_boss_again": TOWER,
    "tower_rush_won": TOWER,  # v0.9.8.4a: a boss rush's kill, in place of tower_boss_again
    "gate_vault_done": GATE, "gate_race_won": GATE,
    "pirates_held": PIRATES,
    "hero_chest": HERO_WAVE, "wave_over": HERO_WAVE, "wave_over_best": HERO_WAVE,
    "wave_retreat": HERO_WAVE, "wave_daily_over": HERO_WAVE, "wave_daily_over_best": HERO_WAVE,
}

# Messages that give one player loot: key -> source.
ONE_PLAYER_KEYS: dict[str, str] = {
    "treasure_dig_item": TREASURE, "treasure_map_dug": TREASURE, "bottle_map": TREASURE,
    "player_item_found": FOUND, "player_item_found_equipped": FOUND,
    "pet_egg_found": EGG, "pet_streak_egg": EGG, "pet_nest_egg": EGG, "stream_quest_egg": EGG,
    "quest_done": QUEST, "quest_weekly_done": QUEST, "quest_event_done": QUEST,
    "quest_chain_finished": QUEST, "streamer_bounty_claimed": QUEST,
    "sub_token_reward": TOKEN, "tictactoe_won_token": TOKEN,
}

COVERAGE = ("Only includes loot announced in chat across the bot's towns (kept for 30 days). "
            "Unannounced loot (such as rewards after a disconnect, or towns with drop messages off) isn't tracked.")


def _plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def utcnow() -> datetime:
    """Now in UTC, naive, as the table stores it."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


# --- [ times ] ----------------------------------------------------------------

def format_time(delta: timedelta) -> str:
    """`Utility.FormatTime(TimeSpan)`: `45s`, `2m 4s`, `5h 12m`, `1d 3h`."""
    total = max(0.0, delta.total_seconds())
    days, rest = divmod(int(total), 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    if total < 3600:
        if total > 60:
            return f"{minutes}m {seconds}s"
        return f"{seconds}s"
    text = ""
    if total > 86400:
        text += f"{days}d "
    text += f"{hours}h "
    if minutes > 1:
        text += f"{minutes}m"
    return text.strip()


_NUMBER_WORDS = {
    "zero": 0, "one": 1, "a": 1, "an": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30,
}
_UNIT_SECONDS = [
    (("seconds", "second", "secs", "sec", "s"), 1),
    (("minutes", "minute", "mins", "min", "m"), 60),
    (("hours", "hour", "hrs", "hr", "h"), 3600),
    (("days", "day", "d"), 86400),
    (("weeks", "week", "wks", "wk", "w"), 604800),
    (("months", "month", "mo"), 2592000),
    (("years", "year", "y"), 31536000),
]
_UNIT_OF = {name: secs for names, secs in _UNIT_SECONDS for name in names}
_UNITS = "|".join(sorted(_UNIT_OF, key=len, reverse=True))
_WORDS = "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True))
# A number word needs a space before its unit, so short words like "am" aren't times.
_NUMBER = rf"\d+(?:\.\d+)?(?=\s*(?:{_UNITS}))|(?:{_WORDS})(?=\s+(?:{_UNITS}))"
_DURATION_PART = re.compile(rf"({_NUMBER})\s*({_UNITS})(?![a-z])")
_DURATION = re.compile(rf"^(?:(?:{_NUMBER})\s*(?:{_UNITS})(?![a-z])[\s,]*)+$")


def parse_duration(text: str) -> timedelta | None:
    """`12h`, `3d`, `2d12h`, `5 days ago`, `from 2 hours`, `last 3 days`, `a week`. None if it is not a time."""
    t = text.strip().lower()
    t = re.sub(r"^(?:from|last|past)\s+", "", t)
    t = re.sub(r"\s+ago$", "", t).strip()
    if not t or not _DURATION.match(t):
        return None
    seconds = 0.0
    for number, unit in _DURATION_PART.findall(t):
        value = _NUMBER_WORDS[number] if number in _NUMBER_WORDS else float(number)
        seconds += value * _UNIT_OF[unit]
    if seconds <= 0:
        return None
    return timedelta(seconds=seconds)


def parse_window(text: str) -> timedelta | None:
    """A window: a duration, or `all` (the whole 30 days). Capped at 30 days. None if unreadable."""
    t = text.strip().lower()
    if t in ("all", "everything", "max"):
        return RETENTION
    if re.fullmatch(r"\d+(?:\.\d+)?", t):  # a bare number is days
        t += "d"
    window = parse_duration(t)
    if window is None:
        return None
    return min(window, RETENTION)


def window_label(window: timedelta) -> str:
    """`last 2 days`, `last 12 hours`, `last 30 minutes`."""
    seconds = int(window.total_seconds())
    for size, one in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size and seconds % size == 0:
            n = seconds // size
            return f"last {n} {one}{'' if n == 1 else 's'}"
    if seconds >= 86400:
        return f"last {seconds / 86400:.1f} days"
    if seconds >= 3600:
        return f"last {seconds / 3600:.1f} hours"
    return f"last {max(1, seconds // 60)} minutes"


def parse_time_arg(text: str | None, now: datetime) -> datetime | None:
    """A tool's `since`/`until`: a duration back from now, or an ISO time. Raises ValueError."""
    if text is None or not str(text).strip():
        return None
    value = str(text).strip()
    if value.lower() == "now":
        return now
    window = parse_window(value)
    if window is not None:
        return now - window
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"Can't read the time {value!r}: use 12h, 3d or an ISO time.") from None
    return _naive_utc(dt)


# --- [ filters ] --------------------------------------------------------------

@dataclass(frozen=True)
class Term:
    kind: str  # "source", "item" or "last"
    value: Any  # a frozenset of sources, an item substring, or a frozenset of sources


@dataclass(frozen=True)
class LootUser:
    """Somebody whose chat name isn't their name in the game: a Kick chatter."""

    user_id: str
    name: str | None = None  # their player in the town `here`, None when they aren't in it
    here: str | None = None


@dataclass
class LootQuery:
    """What to look for. Times are naive UTC."""

    player: str | None = None
    # Instead of `player`, one user's loot: what was recorded under their id, and `name` in the town `here`
    user: LootUser | None = None
    channel_ids: Sequence[str] | None = None
    window: timedelta = DEFAULT_WINDOW
    window_set: bool = False  # the window was asked for, not the default
    until: datetime | None = None
    sources: frozenset[str] | None = None  # the tool's `source`
    item: str | None = None  # the tool's `item`
    terms: list[Term] = field(default_factory=list)
    mode: str = "and"  # how terms combine: "and" or "or"
    text: str = ""  # the filter as typed

    def since(self, now: datetime) -> datetime:
        window = self.window
        if not self.window_set and any(t.kind == "last" for t in self.terms):
            window = RETENTION  # `last raid` finds the last raid however long ago it was
        return now - min(window, RETENTION)


def _source_words(text: str) -> frozenset[str] | None:
    t = text.strip().lower()
    if t in SOURCE_WORDS:
        return SOURCE_WORDS[t]
    # the game matches any filter that contains "raid" or "dungeon"
    if "raid" in t:
        return SOURCE_WORDS["raid"]
    if "dungeon" in t:
        return SOURCE_WORDS["dungeon"]
    return None


def parse_filter(text: str | None, query: LootQuery | None = None) -> LootQuery:
    """Reads `!loot`'s filter text, as PlayerLootManager.Query does, into `query` (or a new one).

    `raid`, `dungeon` and the other source words keep that source's loot;
    `last raid` / `last dungeon` (or `last` and any source) the last such event;
    a time (`5d`, `from 5 days ago`) or `all` sets the window; anything else is
    part of an item's name. Parts joined by ` and ` must all match, by ` or ` any.
    """
    q = query or LootQuery()
    raw = (text or "").strip()
    q.text = raw
    low = raw.lower()
    if not low:
        return q
    q.mode = "and" if " and " in low else "or" if " or " in low else "and"
    for part in re.split(r" and | or ", low):
        p = part.strip()
        if not p:
            continue
        last = re.fullmatch(r"last\s+(.+)", p)
        if last and _source_words(last.group(1)) is not None:
            q.terms.append(Term("last", _source_words(last.group(1))))
            continue
        window = parse_window(p) if p in ("all", "everything") else None
        if window is None:
            duration = parse_duration(p)
            window = min(duration, RETENTION) if duration is not None else None
        if window is not None:
            q.window = window
            q.window_set = True
            continue
        sources = _source_words(p)
        if sources is not None:
            q.terms.append(Term("source", sources))
            continue
        q.terms.append(Term("item", p))
    return q


_FLAG = re.compile(r"(?:^|\s)(--time|--player|-t|-p)(?:[=:]|\s+)(\S+)", re.IGNORECASE)


@dataclass
class LootCommand:
    query: LootQuery
    player: str | None  # --player, if given
    error: str | None = None


def parse_command(text: str | None) -> LootCommand:
    """`!loot [filter] [--time|-t 7d] [--player|-p name]`."""
    rest = text or ""
    time_text = player = None
    for mo in list(_FLAG.finditer(rest)):
        name, value = mo.group(1).lower(), mo.group(2)
        if name in ("--time", "-t"):
            time_text = value
        else:
            player = value.lstrip("@").lower()
    rest = _FLAG.sub(" ", rest).strip()
    q = parse_filter(rest)
    if time_text is not None:
        window = parse_window(time_text)
        if window is None:
            return LootCommand(q, player, f"Couldn't understand the time {time_text!r} — try 12h, 3d, 30d, or all.")
        q.window = window
        q.window_set = True
    return LootCommand(q, player)


# --- [ reward texts ] ---------------------------------------------------------

_SKIP_REWARD = re.compile(
    r"^(?:[\d,.]+\s+coins|.*\bexp|[\d,.]+\s+loyalty points|none|nothing(?: but sand)?|a new look\b.*)$",
    re.IGNORECASE,
)
_COUNTED = re.compile(r"^(an?|[\d,]+)\s+(.+)$", re.IGNORECASE)


def parse_reward(text: str | None) -> list[tuple[str, int]]:
    """The items in a reward text, skipping coins, exp and loyalty points.

    The game writes them as `1,000 coins and 500 Woodcutting exp and a Dragon Sword`
    (QuestChat.Reward, with ` (your … is at the top level …)` after an exp book),
    `1,000 coins, 5 Dragon Sword and 100 loyalty points` (StreamerQuests.Reward), and
    `250 coins and a Rune Sword` (a Treasure Map's chest, BottleUse.Found).
    """
    if not text:
        return []
    t = re.sub(r"\s*\([^()]*\)", "", str(text)).strip().rstrip(".!")
    items: list[tuple[str, int]] = []
    for chunk in t.split(", "):
        for part in re.split(r"\s+and\s+", chunk):
            part = part.strip()
            if not part or _SKIP_REWARD.match(part):
                continue
            mo = _COUNTED.match(part)
            if mo:
                count = mo.group(1).lower()
                amount = 1 if count in ("a", "an") else int(count.replace(",", "") or 1)
                items.append((mo.group(2).strip(), max(1, amount)))
            else:
                items.append((part, 1))
    return items


def _int(value: Any, default: int = 1) -> int:
    try:
        return int(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default


def one_player_loot(key: str, args: Mapping[str, Any], recipient: str = "") -> tuple[str, list[tuple[str, int]]] | None:
    """(player, [(item, amount)]) from a one-player loot message, or None."""
    if key not in ONE_PLAYER_KEYS:
        return None

    def arg(name: str) -> str:
        value = args.get(name)
        return "" if value is None else str(value).strip()

    player = arg("player") or recipient
    match key:
        case "treasure_dig_item":
            items = [(arg("item"), 1)]
        case "treasure_map_dug":
            items = parse_reward(arg("found"))
        case "bottle_map":
            items = [("Treasure Map", 1)]
        case "player_item_found" | "player_item_found_equipped":
            items = [(arg("itemName"), 1)]
        case "pet_egg_found" | "pet_streak_egg" | "pet_nest_egg" | "stream_quest_egg":
            items = [(arg("egg"), 1)]
        case "sub_token_reward":
            items = [(arg("tokenName"), max(1, _int(args.get("amount"))))]
        case "tictactoe_won_token":
            items = [(arg("tokenName"), 1)]
        case _:
            items = parse_reward(arg("reward"))
    items = [(name, n) for name, n in items if name]
    if not player or not items:
        return None
    return player, items


# --- [ storage ] --------------------------------------------------------------

@dataclass
class Loot:
    player: str
    item: str
    amount: int = 1
    user_id: str | None = None


def new_event_id() -> str:
    return uuid.uuid4().hex[:12]


async def _user_ids(session, names: Iterable[str]) -> dict[str, str]:
    names = sorted({n for n in names if n})
    found: dict[str, str] = {}
    for start in range(0, len(names), 500):
        chunk = names[start:start + 500]
        result = await session.execute(
            select(User.twitch_id, func.lower(User.name))
            .where(func.lower(User.name).in_(chunk), User.twitch_id > 0)  # negative ones are Kick users
        )
        for twitch_id, name in result.all():
            if twitch_id is not None:
                found[name] = str(twitch_id)
    return found


async def record_many(
    channel_id: str,
    source: str,
    loots: Sequence[Loot],
    *,
    event_id: str | None = None,
    found_at: datetime | None = None,
    by_name: bool = True,
) -> int:
    """Save one event's loot in one batch. The same player and item are added up. Returns rows written.

    `by_name` finds the players' Twitch ids by their names, which is wrong in a town not on Twitch.
    """
    merged: dict[tuple[str, str], Loot] = {}
    for loot in loots:
        player, item = loot.player.strip().lstrip("@").lower(), loot.item.strip()
        if not player or not item:
            continue
        key = (player, item)
        if key in merged:
            merged[key].amount += max(1, loot.amount)
            merged[key].user_id = merged[key].user_id or loot.user_id
        else:
            merged[key] = Loot(player, item, max(1, loot.amount), loot.user_id)
    if not merged:
        return 0
    event_id = event_id or new_event_id()
    found_at = _naive_utc(found_at) if found_at else utcnow()
    async with get_async_session() as session:
        missing = [l.player for l in merged.values() if not l.user_id]
        ids = await _user_ids(session, missing) if missing and by_name else {}
        rows = [{
            "channel_id": str(channel_id), "event_id": event_id, "source": source,
            "player_name": l.player, "user_id": l.user_id or ids.get(l.player),
            "item_name": l.item, "amount": l.amount, "found_at": found_at,
        } for l in merged.values()]
        for start in range(0, len(rows), INSERT_BATCH):
            await session.execute(insert(LootRecord), rows[start:start + INSERT_BATCH])
    return len(rows)


async def record(channel_id: str, source: str, player: str, item: str, amount: int = 1, *,
                 user_id: str | None = None, event_id: str | None = None,
                 found_at: datetime | None = None) -> int:
    return await record_many(channel_id, source, [Loot(player, item, amount, user_id)],
                             event_id=event_id, found_at=found_at)


async def purge_old_loot(now: datetime | None = None, retention: timedelta = RETENTION) -> int:
    """Delete loot older than the retention window. Returns rows deleted."""
    cutoff = (_naive_utc(now) if now else utcnow()) - retention
    async with get_async_session() as session:
        result = await session.execute(delete(LootRecord).where(LootRecord.found_at < cutoff))
        deleted = result.rowcount or 0
    if deleted:
        logger.info(f"Purged {deleted:,} loot rows older than {cutoff:%Y-%m-%d %H:%M} UTC")
    return deleted


# --- [ queries ] --------------------------------------------------------------

@dataclass
class LootRow:
    player: str
    item: str
    amount: int
    source: str
    channel_id: str
    event_id: str
    found_at: datetime  # naive UTC


def _scope(q: LootQuery, now: datetime, *, with_window: bool = True) -> list:
    conds = []
    if with_window:
        conds.append(LootRecord.found_at >= q.since(now))
    if q.until is not None:
        conds.append(LootRecord.found_at <= q.until)
    if q.user is not None:
        whose = LootRecord.user_id == q.user.user_id
        if q.user.name and q.user.here:
            whose = or_(whose, and_(LootRecord.channel_id == str(q.user.here),
                                    LootRecord.player_name == q.user.name.lower(),
                                    LootRecord.user_id.is_(None)))  # else somebody's who had the name before
        conds.append(whose)
    elif q.player:
        conds.append(LootRecord.player_name == q.player.lower().lstrip("@"))
    if q.channel_ids is not None:
        conds.append(LootRecord.channel_id.in_([str(c) for c in q.channel_ids]))
    return conds


async def _conditions(session, q: LootQuery, now: datetime) -> list:
    conds = _scope(q, now)
    if q.sources is not None:
        conds.append(LootRecord.source.in_(sorted(q.sources)))
    if q.item:
        conds.append(func.lower(LootRecord.item_name).contains(q.item.lower(), autoescape=True))
    term_conds = []
    for term in q.terms:
        if term.kind == "source":
            term_conds.append(LootRecord.source.in_(sorted(term.value)))
        elif term.kind == "item":
            term_conds.append(func.lower(LootRecord.item_name).contains(term.value, autoescape=True))
        elif term.kind == "last":
            scope = _scope(q, now, with_window=False) + [
                LootRecord.found_at >= now - RETENTION, LootRecord.source.in_(sorted(term.value))]
            result = await session.execute(
                select(LootRecord.event_id).where(*scope)
                .order_by(LootRecord.found_at.desc(), LootRecord.id.desc()).limit(1)
            )
            event_id = result.scalar_one_or_none()
            term_conds.append(LootRecord.event_id == event_id if event_id else false())
    if term_conds:
        conds.append(and_(*term_conds) if q.mode == "and" else or_(*term_conds))
    return conds


async def query(q: LootQuery, *, limit: int = MAX_REPLY_ROWS, now: datetime | None = None) -> tuple[list[LootRow], int]:
    """The newest `limit` rows that match, newest first, and how many match in all."""
    now = _naive_utc(now) if now else utcnow()
    async with get_async_session() as session:
        conds = await _conditions(session, q, now)
        total = (await session.execute(select(func.count()).select_from(LootRecord).where(*conds))).scalar() or 0
        result = await session.execute(
            select(LootRecord).where(*conds)
            .order_by(LootRecord.found_at.desc(), LootRecord.id.desc()).limit(max(0, limit))
        )
        rows = [LootRow(r.player_name, r.item_name, r.amount or 1, r.source, r.channel_id, r.event_id,
                        r.found_at) for r in result.scalars().all()]
    return rows, total


GROUP_BY = ("none", "item", "player", "source", "event", "day")


async def summarize(q: LootQuery, group_by: str = "none", *, max_groups: int = TOOL_MAX_GROUPS,
                    now: datetime | None = None) -> dict[str, Any]:
    """Totals of what matches, and its counts by `group_by`, biggest first."""
    if group_by not in GROUP_BY:
        raise ValueError(f"group_by must be one of {', '.join(GROUP_BY)}")
    now = _naive_utc(now) if now else utcnow()
    async with get_async_session() as session:
        conds = await _conditions(session, q, now)
        rows, items, players, events = (await session.execute(
            select(func.count(), func.coalesce(func.sum(LootRecord.amount), 0),
                   func.count(func.distinct(LootRecord.player_name)),
                   func.count(func.distinct(LootRecord.event_id))).where(*conds)
        )).one()
        out: dict[str, Any] = {"totals": {"rows": rows, "items": int(items), "players": players, "events": events}}
        if group_by == "none":
            return out
        amount = func.sum(LootRecord.amount).label("items")
        count = func.count().label("rows")
        if group_by == "event":
            stmt = (select(LootRecord.event_id, func.min(LootRecord.source), func.min(LootRecord.channel_id),
                           func.min(LootRecord.found_at), count, amount,
                           func.count(func.distinct(LootRecord.player_name)))
                    .where(*conds).group_by(LootRecord.event_id)
                    .order_by(func.min(LootRecord.found_at).desc()))
        else:
            column = {
                "item": LootRecord.item_name, "player": LootRecord.player_name,
                "source": LootRecord.source, "day": func.date(LootRecord.found_at),
            }[group_by]
            order = column.desc() if group_by == "day" else amount.desc()
            stmt = (select(column, count, amount, func.count(func.distinct(LootRecord.player_name)))
                    .where(*conds).group_by(column).order_by(order, column))
        group_rows = (await session.execute(stmt.limit(max_groups + 1))).all()
        total_groups = (await session.execute(
            select(func.count()).select_from(stmt.order_by(None).limit(None).subquery())
        )).scalar() or 0
    groups = []
    for r in group_rows[:max_groups]:
        if group_by == "event":
            event_id, source, channel_id, at, n, total_items, n_players = r
            groups.append({"event": len(groups) + 1, "source": source, "channel_id": channel_id,
                           "found_at": at, "rows": n, "items": int(total_items or 0), "players": n_players})
        else:
            key, n, total_items, n_players = r
            groups.append({group_by: str(key), "rows": n, "items": int(total_items or 0), "players": n_players})
    out["groups"] = groups
    out["groups_total"] = total_groups
    return out


async def oldest_found_at() -> datetime | None:
    async with get_async_session() as session:
        return (await session.execute(select(func.min(LootRecord.found_at)))).scalar()


# --- [ replies ] --------------------------------------------------------------

def chat_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def format_entry(row: LootRow, now: datetime, towns: Mapping[str, str] | None = None,
                 here: str | None = None) -> str:
    """`3x Iron Ore - from dungeon 2h 4m ago.`, as GetLoot.cs writes one record.

    Loot from a town other than `here` (the channel id !loot was asked in) names its town:
    `Dragon Sword - from raid in town2 1d 3h ago.`, the town's name unpinged.
    """
    origin = ORIGIN.get(row.source, 'from ' + row.source)
    if here is not None and str(row.channel_id) != str(here):
        town = (towns or {}).get(str(row.channel_id))
        origin += f" in {unping(town)}" if town else " in another town"
    when = f"{origin} {format_time(now - row.found_at)} ago"
    if row.amount > 1:
        return f"{row.amount}x {row.item} - {when}."
    return f"{row.item} - {when}."


def format_reply(rows: Sequence[LootRow], now: datetime | None = None) -> str:
    """The game's !loot reply: every record, newest first."""
    now = _naive_utc(now) if now else utcnow()
    return " ".join(format_entry(r, now) for r in sorted(rows, key=lambda r: r.found_at, reverse=True))


def _utc(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def build_paste(rows: Sequence[LootRow], *, player: str, towns: Mapping[str, str], q: LootQuery,
                now: datetime, total: int) -> tuple[str, str]:
    """(title, Markdown) of a !loot paste: what it shows, by item, then every row."""
    shown_towns = sorted({towns.get(r.channel_id, "?") for r in rows})
    town_text = ", ".join(shown_towns) or "no town"
    label = window_label(q.window if q.window_set or not any(t.kind == "last" for t in q.terms) else RETENTION)
    title = f"Loot · {player} · {town_text}"
    since = q.since(now)
    town_label = "Town" if len(shown_towns) == 1 else "Towns"
    lines = [
        f"# {title}",
        "",
        f"**Player:** {player}  ",
        f"**{town_label}:** {town_text}  ",
        f"**Window:** {label} ({_utc(since)} – {_utc(now)} UTC)  ",
    ]
    if q.text:
        lines.append(f"**Filter:** {q.text}  ")
    items = sum(r.amount for r in rows)
    if items == len(rows):
        count_text = _plural(items, "item", "items")
    else:
        count_text = f"{_plural(items, 'item', 'items')} across {_plural(len(rows), 'drop', 'drops')}"
    lines += ["", f"{count_text}. Only includes loot announced in chat.", ""]
    if total > len(rows):
        lines += [f"Showing the newest {len(rows):,} of {total:,} drops.", ""]
    by_item: dict[str, list[LootRow]] = defaultdict(list)
    for r in rows:
        by_item[r.item].append(r)
    summary = sorted(by_item.items(), key=lambda kv: (-sum(r.amount for r in kv[1]), kv[0].lower()))
    lines += ["## By item", "", md_table(
        ["Item", "Amount", "Times", "From"],
        [[item, sum(r.amount for r in rs), len(rs),
          ", ".join(f"{s} ×{n}" if n > 1 else s for s, n in Counter(r.source for r in rs).most_common())]
         for item, rs in summary],
        align="lrrl",
    )]
    lines += ["", "## All loot", "", md_table(
        ["When (UTC)", "Ago", "Item", "Amount", "From", "Town"],
        [[_utc(r.found_at), format_time(now - r.found_at), r.item, r.amount, r.source,
          towns.get(r.channel_id, "?")] for r in rows],
        align="llrrll",
    )]
    return title, "\n".join(lines) + "\n"


Upload = Callable[..., Awaitable[str | None]]


async def answer(
    cmd: LootCommand,
    *,
    asker: str,
    towns: Mapping[str, str],
    upload: Upload,
    here: str | None = None,
    now: datetime | None = None,
    user: LootUser | None = None,
) -> str | None:
    """The !loot reply, or None for `!loot clear` (which does nothing).

    `asker` is their chat name. `user` says who that is in the loot log when it isn't their name there too.

    `here` is the channel id of the town it was asked in: loot from other towns names its town
    in chat. The paste always has a Town column.
    """
    if cmd.query.text.strip().lower() == "clear":
        return None
    if cmd.error:
        return cmd.error
    now = _naive_utc(now) if now else utcnow()
    player = (cmd.player or asker).lower().lstrip("@")
    own = player == asker.lower()
    q = cmd.query
    if user is not None:
        # A Kick name given with --player is a player's name like any other
        own = cmd.player is None
        if own:
            q.user = user
            player = (user.name or asker).lower()
    q.player = player
    rows, total = await query(q, now=now)
    label = window_label(q.window if q.window_set or not any(t.kind == "last" for t in q.terms) else RETENTION)
    if not rows:
        if q.text:
            return f"The filter '{q.text}' did not yield any result ({label})."
        if own:
            return f"You have not looted anything yet ({label})."
        return f"{player} has not looted anything yet ({label})."
    limit = CHAT_LIMIT - len(asker) - 2
    entries = [format_entry(r, now, towns, here) for r in rows]
    prefix = "" if own else f"{player}: "
    full = prefix + " ".join(entries)
    if total <= len(rows) and chat_length(full) <= limit:
        return full
    title, paste = build_paste(rows, player=player, towns=towns, q=q, now=now, total=total)
    url = None
    try:
        url = await upload(paste, markdown=True, title=title)
    except Exception:
        logger.exception("Could not upload a !loot paste")
    head = prefix + " ".join(entries[:3])
    if url:
        text = f"{head} ✦ More: {url}"
        while chat_length(text) > limit and len(head) > 20:
            head = head[:-20]
            text = f"{head.rstrip()}… ✦ More: {url}"
        return text
    text = full
    while chat_length(text) > limit:
        text = text[: max(0, len(text) - 20)]
    return text.rstrip() + "…"


# --- [ recording from a town ] ------------------------------------------------

class LootRecorder:
    """Records one town's loot. Every write runs in its own task, so chat never waits for it."""

    def __init__(self, channel_id: str, event_kind: Callable[[], str | None] | None = None,
                 clock: Callable[[], float] = time.monotonic, by_name: bool = True):
        """`event_kind` gives the town's last dungeon-like event (`DUNGEON`, `GATE`,
        `BREAK`, or `RAID` for a classic raid), or None when it has seen none. `by_name` is as for `record_many`."""
        self.channel_id = str(channel_id)
        self.by_name = by_name
        self.event_kind = event_kind or (lambda: None)
        self.clock = clock
        self.last_announcement: tuple[str, float] | None = None  # (source, clock time)
        self.tasks: set[asyncio.Task] = set()

    def _spawn(self, coro) -> None:
        async def run():
            try:
                await coro
            except Exception:
                logger.exception(f"Could not record loot in channel {self.channel_id}")
        task = asyncio.create_task(run())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def wait(self) -> None:
        """Wait for the writes in flight (for tests and shutdown)."""
        while self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)

    def announcement(self, key: str) -> None:
        """Note a loot announcement (`ANNOUNCEMENT_SOURCES`) for the next drop burst."""
        source = ANNOUNCEMENT_SOURCES.get(key)
        if source is not None:
            self.last_announcement = (source, self.clock())

    def drop_source(self, header_key: str | None, first_drop_at: float | None) -> str:
        if header_key in ("raid_finished_with_treasure", "dungeon_finished_with_treasure"):
            # Raids and dungeons never run at once, so the last such event says
            # which it was. A won break posts the raid line since v0.9.8.4a and
            # the dungeon line before it.
            try:
                kind = self.event_kind()
            except Exception:
                kind = None
            if header_key == "raid_finished_with_treasure":
                return kind if kind in RAID_VICTORY_SOURCES else RAID
            return kind if kind in DUNGEON_VICTORY_SOURCES else DUNGEON
        if self.last_announcement is not None:
            source, at = self.last_announcement
            when = first_drop_at if first_drop_at is not None else self.clock()
            if -ANNOUNCEMENT_AFTER <= when - at <= ANNOUNCEMENT_BEFORE:
                return source
        return CHEST

    def on_drops(self, entries: Sequence[Any]) -> None:
        """`ChatBursts.on_drops`: save a drop burst, all of it one event."""
        from .chatbursts import DROP_HEADER_KEYS, parse_drops
        drops = parse_drops(list(entries))
        if not drops:
            return
        header = next((e.key for e in entries if e.key in DROP_HEADER_KEYS), None)
        firsts = [getattr(e, "at", None) for e in entries if e.key not in DROP_HEADER_KEYS]
        first = min((t for t in firsts if t is not None), default=None)
        source = self.drop_source(header, first)
        loots = [Loot(player, item) for item, players in drops.items() for player in players]
        self._spawn(record_many(self.channel_id, source, loots, by_name=self.by_name))

    def on_message(self, key: str, args: Mapping[str, Any], recipient: str = "", user_id: str | None = None) -> None:
        """Save a one-player loot message (`ONE_PLAYER_KEYS`)."""
        found = one_player_loot(key, args, recipient)
        if found is None:
            return
        player, items = found
        uid = user_id if user_id and recipient and player.lower() == recipient.lower() else None
        loots = [Loot(player, item, amount, uid) for item, amount in items]
        self._spawn(record_many(self.channel_id, ONE_PLAYER_KEYS[key], loots, by_name=self.by_name))


# --- [ the AI tool ] ----------------------------------------------------------

def make_loot_tools(towns: Callable[[], Mapping[str, str]]) -> list:
    """Builds the read-only `search_loot` tool.

    Args:
        towns: Returns the bot's towns, channel id -> channel name.
    """
    from bot.ai_help.client import ToolError
    from bot.ai_help.types import Tool

    async def search_loot(
        player: str | None = None,
        channel: str | None = None,
        since: str | None = None,
        until: str | None = None,
        source: str | None = None,
        item: str | None = None,
        filter: str | None = None,
        group_by: str = "none",
        limit: int = TOOL_DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        now = utcnow()
        names = dict(towns())
        q = parse_filter(filter)
        if player:
            q.player = str(player).strip().lstrip("@").lower()
        if channel:
            wanted = str(channel).strip().lstrip("#@").lower()
            ids = [cid for cid, name in names.items() if name.lower() == wanted]
            if not ids:
                raise ToolError(f"No town named {channel!r}. Towns: {', '.join(sorted(names.values()))}.")
            q.channel_ids = ids
        try:
            start = parse_time_arg(since, now)
            q.until = parse_time_arg(until, now)
        except ValueError as e:
            raise ToolError(str(e))
        if start is not None:
            q.window = min(max(now - start, timedelta(0)), RETENTION)
            q.window_set = True
        if source:
            sources = SOURCE_WORDS.get(str(source).strip().lower())
            if sources is None:
                raise ToolError(f"Unknown source {source!r}. Sources: {', '.join(SOURCES)}.")
            q.sources = sources
        if item:
            q.item = str(item).strip()
        group_by = (group_by or "none").lower()
        if group_by not in GROUP_BY:
            raise ToolError(f"group_by must be one of {', '.join(GROUP_BY)}.")
        try:
            limit = max(1, min(int(limit), TOOL_MAX_LIMIT))
        except (TypeError, ValueError):
            limit = TOOL_DEFAULT_LIMIT
        summary = await summarize(q, group_by, now=now)
        rows, total = await query(q, limit=limit, now=now)
        oldest = await oldest_found_at()
        since_at = q.since(now)

        def iso(dt: datetime) -> str:
            return dt.replace(microsecond=0).isoformat() + "Z"

        out: dict[str, Any] = {
            "window": {"since": iso(since_at), "until": iso(q.until or now)},
            "totals": summary["totals"],
        }
        if group_by != "none":
            groups = []
            for g in summary["groups"]:
                if group_by == "event":
                    g = dict(g)
                    g["town"] = names.get(g.pop("channel_id"), "?")
                    g["found_at"] = iso(g["found_at"]) if g["found_at"] else None
                groups.append(g)
            out["groups"] = groups
            if summary["groups_total"] > len(groups):
                out["groups_truncated"] = True
        out["rows"] = [{
            "player": r.player, "item": r.item, "amount": r.amount, "source": r.source,
            "town": names.get(r.channel_id, "?"), "found_at": iso(r.found_at),
            "ago": format_time(now - r.found_at),
        } for r in rows]
        out["truncated"] = total > len(rows)
        coverage = COVERAGE
        coverage += f" Oldest logged drop: {iso(oldest)}." if oldest else " No loot logged yet."
        out["coverage"] = coverage
        return out

    string = {"type": "string"}
    return [Tool(
        "search_loot",
        "Search the loot log: items players got in the bot's towns over the last 30 days, as announced in "
        "chat (raid, break, dungeon, gate, tower, hero wave, pirates and chest drops, treasure, items found while "
        "training, pet eggs, quest rewards, tokens). Leave player out to search every player (e.g. who got a "
        "Dragon Sword this week). Returns totals, optional grouped counts, and the newest rows.",
        {"type": "object", "properties": {
            "player": {"type": "string", "description": "A player name. Omit for every player."},
            "channel": {"type": "string", "description": "A town's channel name. Omit for every town."},
            "since": {"type": "string", "description": "How far back: 12h, 3d, all, or an ISO time. At most 30 days; default 2 days."},
            "until": {"type": "string", "description": "End of the window: a duration ago (1d) or an ISO time. Default now."},
            "source": {"type": "string", "enum": list(SOURCES)},
            "item": {"type": "string", "description": "Part of an item name."},
            "filter": {"type": "string", "description": "!loot filter text: raid, dungeon, last raid, last dungeon, a source word, an item name, joined with ' and ' / ' or '."},
            "group_by": {"type": "string", "enum": list(GROUP_BY)},
            "limit": {"type": "integer", "description": f"Newest rows to return (1-{TOOL_MAX_LIMIT}). Default {TOOL_DEFAULT_LIMIT}."},
        }},
        search_loot,
    )]


LOOT_DATA_PROMPT = """## Loot History (`search_loot`)
- 30 days of chat-announced loot across towns (raid/break/dungeon/gate/tower/hero/pirate/chest drops, treasure, training finds, pet eggs, quest rewards, tokens). Omit `player` to search everyone; use `group_by` for counts. Note that only chat-announced loot is tracked."""

LOOT_ORCHESTRATOR_PROMPT = """## Loot History
- `delegate_task(agent='data')` searches 30 days of chat-announced loot (drops, treasure, eggs, quest rewards) for one player or everyone."""

LOOT_RESEARCHER_PROMPT = """## Loot History (`search_loot`, when listed)
- 30 days of chat-announced loot for checking drop rates against code. Never write a player's loot into KB notes."""
