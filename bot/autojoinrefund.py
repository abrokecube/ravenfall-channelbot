"""Auto join refunds: players get back the coins each raid or dungeon auto join cost.

The game charges an auto join when a raid or dungeon opens (RavenNest
`AutoJoinPrices`): 3 × combat level for a raid, at most 1,500, and 5 × combat
level for a dungeon, at most 2,500. In towns with `autojoin_refunds` on, the bot
notes each auto join in `autojoin_refunds`, and players claim the total back as
coins from town stock (`!autorefund`, or the "Claim auto join refund" reward;
`bot/cogs/autojoin_refund.py`). The refund is the price whether or not the player
paid it (a patron joins free).

Detection counts, it doesn't read names (`AutoJoinTracker`). The game announces
auto joins by name (2 to 9 players), by count (10 or more) or in a reply to the
one player. On any of them the bot asks the game for the players in the event,
once, and looks at those it didn't see join by hand (their `join_raid`,
`dungeon_joined`, ... replies since the event started). A dungeon's players are
`InDungeon` only once it starts, so a dungeon's query waits for the start.

Since v0.9.8.4a `players` has each player's auto join counters, `AutoJoin.Raid`
and `AutoJoin.Dungeon`: the joins left, -1 for always, 0 for off. An auto join
takes one off, so 0 after the join is either a player's last auto join or none.
When an event opens the tracker keeps the counters from the town's last `players`
answer (`cached_players`, no new query) to tell them apart (`auto_joined`). A
player the counters say auto joined is a sure joiner. One they can't settle (0
with nothing earlier, an unchanged count, an older game without the columns)
counts only if the announcement has room for every such player. More sure joiners
than announced, or only unsure ones and too many of them, records nothing.

A player can claim at most `CLAIM_LIMIT` coins in any `CLAIM_WINDOW` (from
`autojoin_refund_claims`), oldest refunds first, never part of one.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from sqlalchemy import String, case, cast, delete, func, insert, literal, select, update

from database.identity import related_user_ids
from database.models import AutoJoinRefund, AutoJoinRefundClaim, Character
from database.session import get_async_session

logger = logging.getLogger(__name__)

RAID = "raid"
DUNGEON = "dungeon"

RAID_PRICE_PER_LEVEL, RAID_PRICE_MAX = 3, 1_500
DUNGEON_PRICE_PER_LEVEL, DUNGEON_PRICE_MAX = 5, 2_500

CLAIM_LIMIT = 50_000_000
CLAIM_WINDOW = timedelta(hours=12)
TOWN_LIMIT_WINDOW = timedelta(days=1)
RETENTION = timedelta(days=30)

# Replies to a player who joined by hand
MANUAL_JOIN_KEYS = {
    "join_raid": RAID,
    "raid_scroll_used_joined": RAID,
    "join_raid_from_tower": RAID,
    "dungeon_joined": DUNGEON,
    "dungeon_scroll_used_joined": DUNGEON,
    "dungeon_join_from_tower": DUNGEON,
}
# v0.9.8.4a `!auto use` (and `!raid start 50`) starting an event with the
# player's scroll, which joins them like a hand join: the kind is in `itemName`
SCROLL_JOIN_KEYS = frozenset({"auto_use_scroll_used"})
# An event opening
START_KEYS = {
    "raid_start": RAID,
    "raid_start_code": RAID,
    "raid_start_element": RAID,
    "raid_start_code_element": RAID,
    "dungeon_spawned": DUNGEON,
    "dungeon_available_code": DUNGEON,
}
# Auto join announcements, by names or by count, and replies to the one player
NAMES_KEYS = {"raid_auto_joined": RAID, "dungeon_auto_joined": DUNGEON}
COUNT_KEYS = {"raid_auto_joined_count": RAID, "dungeon_auto_joined_count": DUNGEON}
ONE_PLAYER_KEYS = {
    "auto_raid_joined": RAID,
    "auto_raid_joined_count": RAID,
    "autojoin_raid_joined_counter": RAID,
    "auto_dungeon_joined": DUNGEON,
    "auto_dungeon_joined_count": DUNGEON,
}
AUTOJOIN_KEYS = {**NAMES_KEYS, **COUNT_KEYS, **ONE_PLAYER_KEYS}
TRACKED_KEYS = frozenset({*MANUAL_JOIN_KEYS, *SCROLL_JOIN_KEYS, *START_KEYS, *AUTOJOIN_KEYS})
# The keys whose arguments the tracker reads
ARGS_KEYS = frozenset({*SCROLL_JOIN_KEYS, *AUTOJOIN_KEYS})


def scroll_kind(item_name: Any) -> str | None:
    """`RAID` for a Raid Scroll, `DUNGEON` for a Dungeon Scroll, else None."""
    name = str(item_name or "").lower()
    if "raid" in name:
        return RAID
    if "dungeon" in name:
        return DUNGEON
    return None

# A scroll user's "used a scroll and joined" reply comes just before the event's
# opening announcement, so a start keeps the joins of these last seconds.
START_GRACE = 15.0
# The game announces auto joins right after the opening (after one server call).
# Later ones belong to an event whose start the bot didn't see.
AUTOJOIN_WINDOW = 180.0
# How long after the players query to wait for hand-join replies still on the way
SETTLE_SECONDS = 2.0


def utcnow() -> datetime:
    """Naive UTC, as the tables keep it."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def price(kind: str, combat_level: int) -> int:
    """What the game charges for one auto join at this combat level."""
    level = max(0, int(combat_level or 0))
    if kind == RAID:
        return min(RAID_PRICE_PER_LEVEL * level, RAID_PRICE_MAX)
    return min(DUNGEON_PRICE_PER_LEVEL * level, DUNGEON_PRICE_MAX)


def announced_count(key: str, args: Mapping[str, Any]) -> int | None:
    """How many players an auto join message says joined, or None if it can't be read."""
    if key in ONE_PLAYER_KEYS:
        return 1
    if key in COUNT_KEYS:
        try:
            return int(str(args.get("playerCount", "")).replace(",", "").strip())
        except ValueError:
            return None
    if key in NAMES_KEYS:
        names = [n for n in str(args.get("playerNames", "")).split(",") if n.strip()]
        return len(names) or None
    return None


def auto_counter(player: Mapping[str, Any], kind: str) -> int | None:
    """The player's `AutoJoin.Raid` or `AutoJoin.Dungeon` (v0.9.8.4a): joins left, -1 for always, 0 for off.

    None if the row has no such column (an older game).
    """
    autojoin = player.get("autojoin")
    if not isinstance(autojoin, Mapping):
        return None
    value = autojoin.get(kind)
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def auto_joined(now: int | None, before: int | None) -> bool:
    """Whether the counters of a player in the event, not seen joining by hand, show an auto join.

    `now` is the counter after the join, `before` the one from when the event
    opened (None if unknown). True if it went down by one, is always on, or is on
    with nothing earlier to compare. False when they can't tell: 0 with no
    earlier count (off, or the last one used), an unchanged count (the earlier
    answer may have come after the join), or no counter at all.
    """
    if now is None:
        return False
    if now == -1:
        return True
    if before is None:
        return now > 0
    return before > 0 and now == before - 1


def _combat_level(player: Mapping[str, Any]) -> int:
    stats = player.get("stats") or {}
    level = stats.get("combatlevel", 0) if isinstance(stats, Mapping) else 0
    if isinstance(level, Mapping):
        level = level.get("level", 0)
    try:
        return int(level or 0)
    except (TypeError, ValueError):
        return 0


@dataclass
class Joiner:
    char_id: str
    name: str
    combat_level: int


# --- [ recording ] ------------------------------------------------------------

async def _twitch_ids(session, char_ids: Iterable[str]) -> dict[str, str]:
    char_ids = sorted({c for c in char_ids if c})
    found: dict[str, str] = {}
    for start in range(0, len(char_ids), 500):
        chunk = char_ids[start:start + 500]
        result = await session.execute(
            select(Character.id, Character.twitch_id).where(Character.id.in_(chunk))
        )
        for char_id, twitch_id in result.all():
            if twitch_id is not None:
                found[char_id] = str(twitch_id)
    return found


async def record_refunds(channel_id: str, kind: str, joiners: Sequence[Joiner],
                         now: datetime | None = None) -> int:
    """Save one refund per auto joiner. A character with no known Twitch ID is resolved at claim."""
    joiners = [j for j in joiners if j.char_id]
    if not joiners:
        return 0
    now = _naive_utc(now) if now else utcnow()
    async with get_async_session() as session:
        ids = await _twitch_ids(session, (j.char_id for j in joiners))
        rows = [{
            "twitch_id": ids.get(j.char_id), "char_id": j.char_id, "channel_id": str(channel_id),
            "kind": kind, "coins": price(kind, j.combat_level), "timestamp": now,
        } for j in joiners]
        await session.execute(insert(AutoJoinRefund), rows)
    logger.info(
        f"Auto join refunds in channel {channel_id}: {kind} for "
        + ", ".join(f"{j.name} ({price(kind, j.combat_level):,})" for j in joiners)
    )
    return len(rows)


async def purge_old_refunds(now: datetime | None = None, retention: timedelta = RETENTION) -> int:
    """Delete claimed refunds and claims older than the retention window. Unclaimed refunds stay."""
    cutoff = (_naive_utc(now) if now else utcnow()) - retention
    async with get_async_session() as session:
        result = await session.execute(delete(AutoJoinRefund).where(
            AutoJoinRefund.claim_id.is_not(None), AutoJoinRefund.timestamp < cutoff,
        ))
        deleted = result.rowcount or 0
        await session.execute(delete(AutoJoinRefundClaim).where(AutoJoinRefundClaim.timestamp < cutoff))
    if deleted:
        logger.info(f"Purged {deleted:,} claimed auto join refunds older than {cutoff:%Y-%m-%d %H:%M} UTC")
    return deleted


# --- [ detection in a town ] --------------------------------------------------

class AutoJoinTracker:
    """Finds one town's auto joiners and records their refunds.

    `players` is a fresh `players` query (`RFChannel.get_players(fresh=True)`);
    `wait_started(kind)` waits until the event has started and says whether it
    did; `cached_players` is the town's last `players` answer, without a query
    (`RFChannel.cached_players`), read for its auto join counters when an event
    opens. Lookups and writes run in their own tasks, so chat never waits for them.
    """

    def __init__(
        self,
        channel_id: str,
        players: Callable[[], Awaitable[list[dict] | None]],
        wait_started: Callable[[str], Awaitable[bool]] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        settle: float = SETTLE_SECONDS,
        town: str = "",
        cached_players: Callable[[], Sequence[Mapping[str, Any]] | None] | None = None,
    ):
        self.channel_id = str(channel_id)
        self.players = players
        self.wait_started = wait_started
        self.clock = clock
        self.settle = settle
        self.town = town or self.channel_id
        # character ID -> clock time it joined by hand (or was counted as an auto joiner)
        self.manual: dict[str, dict[str, float]] = {RAID: {}, DUNGEON: {}}
        self.started_at: dict[str, float | None] = {RAID: None, DUNGEON: None}
        self.cached_players = cached_players
        # character ID -> its auto join counter from when the event opened
        self.counters_before: dict[str, dict[str, int]] = {RAID: {}, DUNGEON: {}}
        self.locks: dict[str, asyncio.Lock] = {RAID: asyncio.Lock(), DUNGEON: asyncio.Lock()}
        self.tasks: set[asyncio.Task] = set()

    def _spawn(self, coro) -> None:
        async def run():
            try:
                await coro
            except Exception:
                logger.exception(f"{self.town}: could not record auto join refunds")
        task = asyncio.create_task(run())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def wait(self) -> None:
        """Wait for the lookups and writes in flight (for tests and shutdown)."""
        while self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)

    def on_message(self, key: str, args: Mapping[str, Any], char_id: str | None = None) -> None:
        """A game message with a key in `TRACKED_KEYS`. `char_id` is the recipient's, for replies."""
        now = self.clock()
        if key in START_KEYS:
            kind = START_KEYS[key]
            self.started_at[kind] = now
            manual = self.manual[kind]
            for cid, at in list(manual.items()):
                if now - at > START_GRACE:
                    del manual[cid]
            self.counters_before[kind] = self._cached_counters(kind)
        elif key in MANUAL_JOIN_KEYS:
            if char_id:
                self.manual[MANUAL_JOIN_KEYS[key]][str(char_id)] = now
        elif key in SCROLL_JOIN_KEYS:
            kind = scroll_kind(args.get("itemName"))
            if char_id and kind:
                self.manual[kind][str(char_id)] = now
        elif key in AUTOJOIN_KEYS:
            kind = AUTOJOIN_KEYS[key]
            started = self.started_at[kind]
            if started is None or now - started > AUTOJOIN_WINDOW:
                logger.info(f"{self.town}: {key} for a {kind} the bot didn't see start; no refunds recorded")
                return
            count = announced_count(key, args)
            if count is None:
                logger.warning(f"{self.town}: could not read the count of {key} {dict(args)!r}")
                return
            self._spawn(self._find_and_record(kind, count, key))

    def _cached_counters(self, kind: str) -> dict[str, int]:
        """Each character's auto join counter in the town's last `players` answer."""
        if self.cached_players is None:
            return {}
        try:
            players = self.cached_players() or []
        except Exception:
            logger.warning(f"{self.town}: could not read the last players answer", exc_info=True)
            return {}
        counters = {}
        for p in players:
            value = auto_counter(p, kind)
            if value is not None and p.get("id"):
                counters[str(p["id"])] = value
        return counters

    async def _find_and_record(self, kind: str, count: int, key: str) -> None:
        event = self.started_at[kind]
        async with self.locks[kind]:
            if kind == DUNGEON and self.wait_started is not None:
                if not await self.wait_started(kind):
                    logger.info(f"{self.town}: the dungeon never started; no auto join refunds recorded")
                    return
            if self.started_at[kind] != event:
                logger.info(f"{self.town}: another {kind} opened before {key} was looked up; no refunds recorded")
                return
            players = await self.players()
            if players is None:
                logger.warning(f"{self.town}: no players query answer for {key}; no refunds recorded")
                return
            if self.settle > 0:
                await asyncio.sleep(self.settle)
            in_event = "inraid" if kind == RAID else "indungeon"
            manual = self.manual[kind]
            before = self.counters_before[kind]
            sure: list[Joiner] = []
            unsure: list[Joiner] = []
            for p in players:
                cid = str(p.get("id") or "")
                if not p.get(in_event) or not cid or cid in manual:
                    continue
                joiner = Joiner(cid, str(p.get("name", "")), _combat_level(p))
                if auto_joined(auto_counter(p, kind), before.get(cid)):
                    sure.append(joiner)
                else:
                    unsure.append(joiner)
            if len(sure) > count or (not sure and len(unsure) > count):
                found = [*sure, *unsure]
                logger.warning(
                    f"{self.town}: {key} announced {count} but {len(found)} players in the {kind} "
                    f"weren't seen joining ({len(sure)} by their auto join counters): "
                    f"{', '.join(j.name for j in found)}; no refunds recorded"
                )
                return
            if len(sure) + len(unsure) <= count:
                joiners = [*sure, *unsure]
            else:
                joiners = sure
                logger.info(
                    f"{self.town}: {key} announced {count}, {len(sure)} by their auto join counters; "
                    f"left out {', '.join(j.name for j in unsure)}, whose counters don't show an auto join"
                )
            if len(joiners) < count:
                logger.info(f"{self.town}: {key} announced {count}, found {len(joiners)}")
            now = self.clock()
            for j in joiners:
                manual[j.char_id] = now
        if joiners:
            await record_refunds(self.channel_id, kind, joiners)


# --- [ claiming ] -------------------------------------------------------------

@dataclass
class Balance:
    unclaimed: int          # coins waiting, in every town
    claimable: int          # what a claim now would pay
    paid_in_window: int     # paid out in the last CLAIM_WINDOW
    after: datetime | None  # when `next_amount` can be claimed, if not now
    next_amount: int        # min(unclaimed, CLAIM_LIMIT)
    town_limited: bool = False
    raids: int = 0
    dungeons: int = 0


@dataclass
class TotalBalance:
    """Combined unclaimed auto-join refund balance across all players.

    Attributes:
        unclaimed: Total unclaimed coins across all players and towns.
        players: Distinct players with unclaimed coins, grouped by Twitch ID
            when known and otherwise by character ID.
        refunds: Number of unclaimed refund entries with positive coins.
        raids: Number of unclaimed raid refund entries with positive coins.
        dungeons: Number of unclaimed dungeon refund entries with positive coins.
    """

    unclaimed: int
    players: int
    refunds: int
    raids: int = 0
    dungeons: int = 0


@dataclass
class ClaimResult:
    sent: int
    balance: Balance        # after the claim
    claim_id: int | None = None
    raids: int = 0
    dungeons: int = 0


class NothingToClaim(Exception):
    pass


class LimitReached(Exception):
    def __init__(self, balance: Balance):
        super().__init__("claim limit reached")
        self.balance = balance


class TownLimitReached(Exception):
    pass


async def _resolve_char_rows(session, twitch_id: str) -> None:
    """Give unclaimed rows saved with only a character ID this user's Twitch ID."""
    try:
        tid = int(twitch_id)
    except (TypeError, ValueError):
        return
    chars = select(Character.id).where(Character.twitch_id == tid)
    await session.execute(
        update(AutoJoinRefund)
        .where(AutoJoinRefund.twitch_id.is_(None), AutoJoinRefund.claim_id.is_(None),
               AutoJoinRefund.char_id.in_(chars))
        .values(twitch_id=str(twitch_id))
    )


@dataclass
class RefundRow:
    id: int
    coins: int
    kind: str = RAID


def _count_kinds(rows: Sequence[RefundRow]) -> tuple[int, int]:
    """Count positive-coin raid and dungeon refund rows.

    Args:
        rows: Refund rows to count.

    Returns:
        Tuple of ``(raids, dungeons)`` with positive coin values.
    """
    raids = sum(1 for r in rows if r.coins > 0 and r.kind == RAID)
    dungeons = sum(1 for r in rows if r.coins > 0 and r.kind == DUNGEON)
    return raids, dungeons


async def _unclaimed(session, twitch_id: str) -> list[RefundRow]:
    """The user's unclaimed refunds, oldest first."""
    result = await session.execute(
        select(AutoJoinRefund.id, AutoJoinRefund.coins, AutoJoinRefund.kind)
        .where(AutoJoinRefund.twitch_id == str(twitch_id), AutoJoinRefund.claim_id.is_(None))
        .order_by(AutoJoinRefund.timestamp, AutoJoinRefund.id)
    )
    return [RefundRow(i, c, k) for i, c, k in result.all()]


async def _window_claims(session, twitch_id: str, now: datetime) -> list[tuple[datetime, int]]:
    """(time, coins) of the user's claims in the last CLAIM_WINDOW, oldest first.

    Those under another id they had meanwhile count too, or linking and unlinking a Kick
    account would start a new limit each time.
    """
    ids = await related_user_ids(session, twitch_id, now - CLAIM_WINDOW)
    result = await session.execute(
        select(AutoJoinRefundClaim.timestamp, AutoJoinRefundClaim.coins)
        .where(AutoJoinRefundClaim.twitch_id.in_(ids),
               AutoJoinRefundClaim.timestamp > now - CLAIM_WINDOW)
        .order_by(AutoJoinRefundClaim.timestamp, AutoJoinRefundClaim.id)
    )
    return [(t, c) for t, c in result.all()]


async def _town_paid(session, channel_id: str, now: datetime) -> int:
    result = await session.execute(
        select(func.coalesce(func.sum(AutoJoinRefundClaim.coins), 0))
        .where(AutoJoinRefundClaim.channel_id == str(channel_id),
               AutoJoinRefundClaim.timestamp > now - TOWN_LIMIT_WINDOW)
    )
    return int(result.scalar() or 0)


def _take(rows: Sequence[RefundRow], allowance: int) -> list[RefundRow]:
    """The oldest rows that fit in `allowance`, stopping at the first that doesn't."""
    taken, total = [], 0
    for row in rows:
        if total + row.coins > allowance:
            break
        taken.append(row)
        total += row.coins
    return taken


def _round_up_minute(dt: datetime) -> datetime:
    if dt.second or dt.microsecond:
        dt = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return dt


def available_after(claims: Sequence[tuple[datetime, int]], wanted: int, now: datetime,
                    limit: int = CLAIM_LIMIT, window: timedelta = CLAIM_WINDOW) -> datetime | None:
    """The earliest time (rounded up to the minute) at which `wanted` coins fit under the limit.

    `claims` are (time, coins) of the claims in the window. None if `wanted` fits now.
    """
    recent = sorted((t, c) for t, c in claims if t > now - window)
    room = limit - sum(c for _, c in recent)
    need = wanted - room
    if need <= 0:
        return None
    freed = 0
    for t, c in recent:
        freed += c
        if freed >= need:
            return _round_up_minute(t + window)
    return _round_up_minute(recent[-1][0] + window) if recent else None


def _balance(rows: Sequence[RefundRow], claims: Sequence[tuple[datetime, int]], now: datetime,
             town_room: int | None = None) -> Balance:
    unclaimed = sum(r.coins for r in rows)
    raids, dungeons = _count_kinds(rows)
    paid = sum(c for t, c in claims if t > now - CLAIM_WINDOW)
    allowance = max(0, CLAIM_LIMIT - paid)
    town_limited = False
    if town_room is not None and town_room < allowance:
        allowance = max(0, town_room)
        town_limited = True
    claimable = sum(r.coins for r in _take(rows, allowance))
    next_amount = min(unclaimed, CLAIM_LIMIT)
    after = None
    if claimable < unclaimed:
        after = available_after(claims, next_amount, now)
    return Balance(unclaimed, claimable, paid, after, next_amount, town_limited, raids, dungeons)


async def balance(twitch_id: str, *, channel_id: str | None = None, town_daily_limit: int = 0,
                  now: datetime | None = None) -> Balance:
    now = _naive_utc(now) if now else utcnow()
    async with get_async_session() as session:
        await _resolve_char_rows(session, twitch_id)
        rows = await _unclaimed(session, twitch_id)
        claims = await _window_claims(session, twitch_id, now)
        town_room = None
        if channel_id is not None and town_daily_limit > 0:
            town_room = town_daily_limit - await _town_paid(session, channel_id, now)
    return _balance(rows, claims, now, town_room)


async def total_balance(exclude_char_ids: Iterable[str] = ()) -> TotalBalance:
    """Return the combined unclaimed auto-join refund balance across all users.

    Args:
        exclude_char_ids: Character IDs whose refunds are left out, in any case (the
            streamer's helper characters, for `!autorefund total`).

    Returns:
        A ``TotalBalance`` summarizing all unclaimed coins, distinct players,
        and unclaimed refund entries (total, raids, and dungeons).
    """
    resolved_twitch_id = func.coalesce(AutoJoinRefund.twitch_id, cast(Character.twitch_id, String))
    owner_key = case(
        (resolved_twitch_id.is_not(None), literal("u:").concat(resolved_twitch_id)),
        else_=literal("c:").concat(AutoJoinRefund.char_id),
    )
    raid_count = func.coalesce(func.sum(case((AutoJoinRefund.kind == RAID, 1), else_=0)), 0)
    dungeon_count = func.coalesce(func.sum(case((AutoJoinRefund.kind == DUNGEON, 1), else_=0)), 0)
    excluded = list({char_id.lower() for char_id in exclude_char_ids})
    async with get_async_session() as session:
        result = await session.execute(
            select(
                func.coalesce(func.sum(AutoJoinRefund.coins), 0),
                func.count(func.distinct(owner_key)),
                func.count(AutoJoinRefund.id),
                raid_count,
                dungeon_count,
            )
            .outerjoin(Character, Character.id == AutoJoinRefund.char_id)
            .where(
                AutoJoinRefund.claim_id.is_(None),
                AutoJoinRefund.coins > 0,
                func.lower(AutoJoinRefund.char_id).not_in(excluded),
            )
        )
        unclaimed, players, refunds, raids, dungeons = result.one()
    return TotalBalance(
        int(unclaimed or 0),
        int(players or 0),
        int(refunds or 0),
        int(raids or 0),
        int(dungeons or 0),
    )


async def claim(
    twitch_id: str,
    channel_id: str,
    send: Callable[[int], Awaitable[Any]],
    *,
    town_daily_limit: int = 0,
    now: Callable[[], datetime] | None = None,
) -> ClaimResult:
    """Pay out the oldest unclaimed refunds that fit under the limits, with `send(coins)`.

    The caller holds the user's credit lock. Rows are marked claimed only after
    `send` returns. If `send` raises with `items_sent` (a partial send), the rows
    those coins cover are marked and the claim saved before the error goes on.

    Raises:
        NothingToClaim, LimitReached (with the balance), TownLimitReached, or what `send` raised.
    """
    twitch_id = str(twitch_id)
    now = now or (lambda: utcnow())
    start = _naive_utc(now())
    async with get_async_session() as session:
        await _resolve_char_rows(session, twitch_id)
        rows = await _unclaimed(session, twitch_id)
        claims = await _window_claims(session, twitch_id, start)
        town_room = None
        if town_daily_limit > 0:
            town_room = town_daily_limit - await _town_paid(session, channel_id, start)
    before = _balance(rows, claims, start, town_room)
    if not rows:
        raise NothingToClaim()
    taken = _take(rows, before.claimable)
    if not taken:
        if before.town_limited:
            raise TownLimitReached()
        raise LimitReached(before)
    total = sum(r.coins for r in taken)

    try:
        await send(total)
    except Exception as e:
        sent = int(getattr(e, "items_sent", 0) or 0)
        if sent > 0:
            await _save_claim(twitch_id, channel_id, sent, _take(taken, sent), _naive_utc(now()))
        raise
    claim_id = await _save_claim(twitch_id, channel_id, total, taken, _naive_utc(now()))

    after_time = _naive_utc(now())
    left = rows[len(taken):]
    claims_after = [*claims, (after_time, total)]
    taken_raids, taken_dungeons = _count_kinds(taken)
    return ClaimResult(
        total,
        _balance(left, claims_after, after_time),
        claim_id,
        taken_raids,
        taken_dungeons,
    )


async def _save_claim(twitch_id: str, channel_id: str, coins: int, rows: Sequence[RefundRow],
                      at: datetime) -> int:
    async with get_async_session() as session:
        result = await session.execute(insert(AutoJoinRefundClaim).values(
            twitch_id=str(twitch_id), channel_id=str(channel_id), coins=coins, timestamp=at,
        ))
        claim_id = result.inserted_primary_key[0]
        ids = [r.id for r in rows]
        for start in range(0, len(ids), 500):
            await session.execute(
                update(AutoJoinRefund)
                .where(AutoJoinRefund.id.in_(ids[start:start + 500]), AutoJoinRefund.claim_id.is_(None))
                .values(claim_id=claim_id)
            )
    logger.info(f"Auto join refund claim {claim_id}: {coins:,} coins to {twitch_id} in channel {channel_id}")
    return claim_id


# --- [ replies ] --------------------------------------------------------------

def format_after(dt: datetime) -> str:
    return f"{dt:%H:%M} UTC"


def format_event_counts(raids: int, dungeons: int) -> str:
    """Format raid and dungeon counts for chat replies.

    Args:
        raids: Number of raid refunds.
        dungeons: Number of dungeon refunds.

    Returns:
        Formatted count phrase such as ``"2 raids and 1 dungeon"``, ``"1 raid"``,
        or ``""`` when both counts are zero.
    """
    parts: list[str] = []
    if raids > 0:
        parts.append(f"{raids:,} {'raid' if raids == 1 else 'raids'}")
    if dungeons > 0:
        parts.append(f"{dungeons:,} {'dungeon' if dungeons == 1 else 'dungeons'}")
    return " and ".join(parts)


def _more_text(b: Balance, *, use_unclaimed_if_no_after: bool) -> str:
    """Format the follow-up sentence describing remaining claimable refunds.

    Args:
        b: Remaining unclaimed balance.
        use_unclaimed_if_no_after: When ``b.after`` is None, report ``b.unclaimed``
            instead of ``b.next_amount`` (used after a claim stopped by a town limit).

    Returns:
        Human-readable sentence for remaining refunds.
    """
    events = format_event_counts(b.raids, b.dungeons)
    amount = b.next_amount if (b.after is not None or not use_unclaimed_if_no_after) else b.unclaimed
    when = f" after {format_after(b.after)}" if b.after is not None else ""
    if events:
        if amount >= b.unclaimed:
            return f"You can claim {amount:,} more ({events}){when}."
        return f"You can claim {amount:,} more{when} ({b.unclaimed:,} coins left for {events})."
    return f"You can claim {amount:,} more{when}."


def sent_text(result: ClaimResult) -> str:
    """Format a completed claim reply with coin and event counts.

    Args:
        result: Result of a completed refund claim.

    Returns:
        Human-readable reply text.
    """
    events = format_event_counts(result.raids, result.dungeons)
    for_events = f" for {events}" if events else ""
    text = f"Sent {result.sent:,} coins{for_events}."
    b = result.balance
    if b.unclaimed <= 0:
        return text
    return f"{text} {_more_text(b, use_unclaimed_if_no_after=True)}"


def limit_text(b: Balance) -> str:
    """Format the reply when the 12-hour claim limit is used up.

    Args:
        b: Caller's current auto-join refund balance.

    Returns:
        Human-readable reply text.
    """
    return (
        f"You've reached the 12-hour claim limit ({b.paid_in_window:,} coins). "
        f"{_more_text(b, use_unclaimed_if_no_after=False)}"
    )


def balance_text(b: Balance) -> str:
    """Format a player's unclaimed auto-join refund balance for chat.

    Args:
        b: Caller's current auto-join refund balance.

    Returns:
        Human-readable reply text.
    """
    if b.unclaimed <= 0:
        return "You have no auto-join refunds to claim."
    events = format_event_counts(b.raids, b.dungeons)
    for_events = f" for {events}" if events else ""
    if b.claimable >= b.unclaimed:
        comma = "," if events else ""
        return f"You have {b.unclaimed:,} coins in auto-join refunds{for_events}{comma} ready to claim."
    if b.claimable <= 0:
        if b.after is not None:
            return (
                f"You have {b.unclaimed:,} coins in auto-join refunds{for_events} "
                f"(12-hour limit reached — you can claim {b.next_amount:,} after {format_after(b.after)})."
            )
        if b.town_limited:
            return (
                f"You have {b.unclaimed:,} coins in auto-join refunds{for_events}, "
                "but this town has reached its daily payout limit."
            )
        return f"You have {b.unclaimed:,} coins in auto-join refunds{for_events}, none claimable right now."
    text = f"You have {b.unclaimed:,} coins in auto-join refunds{for_events} ({b.claimable:,} claimable now"
    if b.after is not None:
        text += f", or {b.next_amount:,} after {format_after(b.after)}"
    elif b.town_limited:
        text += "; this town has reached its daily payout limit"
    return text + ")."


def total_balance_text(total: TotalBalance) -> str:
    """Format the combined unclaimed auto-join refund balance for chat.

    Args:
        total: Combined unclaimed balance summary across all users.

    Returns:
        Human-readable reply text.
    """
    if total.unclaimed <= 0:
        return "There are no unclaimed auto-join refunds."
    user_word = "user" if total.players == 1 else "users"
    events = format_event_counts(total.raids, total.dungeons)
    for_events = f" for {events}" if events else ""
    return (
        f"Total unclaimed auto-join refunds: {total.unclaimed:,} coins"
        f"{for_events} across {total.players:,} {user_word}."
    )
