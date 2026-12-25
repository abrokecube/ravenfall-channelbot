"""What the owner's helpers do in the game: use scrolls, join, leave, sail and say commands.

`HelperActions` (`manager.helper_actions`) sends the game the messages RavenBot would send for
the helpers, through each town's own link (bot/townlink.py). It replaces ravenfall-multichat's
`?` commands, and is the only place that builds a helper's sender. Who has what comes from the
registry (registry.py).

- **Nothing is sent twice.** A command without an answer may have been carried out, so what the
  game shows afterwards (its raid, dungeon, ferry or multiplier) settles it, or it stays
  `UNKNOWN` and counts as used in the registry.
- **Joins** need the account's Twitch id, name and character number as RavenNest has them: an
  unknown id creates an account and another name renames the character. So only what the
  registry has read from RavenNest is used, never a name alone, and it's read again before a join
  if that was a while ago: a number the account no longer has creates a character.
- **A helper taken out of a town comes back.** It's saved in `helper_leavers` before it leaves
  and stays there until the game shows it again. `restore_leavers` puts back who was left out.

Commands run on several event loops, so the locks here work across them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import threading
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any

from bot.config import BOT, TWITCH, get_settings
from bot.eventinfo import gate_loading
from bot.gamecommands import CommandRefused, TranslateContext, translate
from bot.gameio import get_sender_str
from bot.gifting import gift_lock
from bot.message_builders import RavenBotMessageBuilder, SenderBuilder
from bot.models import RFChannelSubEvent
from bot.ravenfallloc import decode_obscured
from database.models import HelperLeaver
from database.session import get_async_session
from database.utils import (
    delete_helper_leaver,
    get_channel_sender_map,
    load_helper_leavers,
    save_helper_leaver,
)

from .refresh import read_account
from .registry import NEVER_RANDOM_LOGINS, HelperCharacter, HelperItem, HelperRegistry, StockUnknown
from .source import _one_per_account

if TYPE_CHECKING:
    from bot.models import RavenfallMessage
    from bot.ravenfallchannel import RFChannel
    from bot.ravenfallloc import TranslatedString
    from bot.ravenfallmanager import RFChannelManager

logger = logging.getLogger(__name__)

REPLY_TIMEOUT = 15
SILENT_TIMEOUT = 2  # for commands the game doesn't answer when they work
# A game that prepares a dungeon answers nothing meanwhile, not even queries
SETTLE_SECONDS = 90
SETTLE_GRACE_SECONDS = 10  # how long after the timeout an event may still show up
EXP_SETTLE_SECONDS = 45
POLL_SECONDS = 2

# How many helpers may turn out to have no scroll, or not to be there, before giving up
MAX_SCROLL_TRIES = 5
# How long a helper who had no scroll after all is only asked last
EMPTY_SECONDS = 600
EXP_LIMIT = 100  # the highest multiplier

CONFIRM_SECONDS = 20  # for a join or leave to show in the game
RELOG_PAUSE = 5  # between leaving and joining, as multichat did
RELOG_JOINS = 3
SEND_GAP = 0.5  # between commands for several helpers
JOIN_READ_MAX_AGE = 120  # a character read from RavenNest longer ago is read again before it joins
JOIN_READ_TIMEOUT = 15
JOIN_READ_FAILURES = 3  # accounts that can't be read before the other joins aren't tried either

RELOG, RESTART = "relog", "restart"
# How long `restore_leavers` leaves a new leaver to whoever took it out
RESTORE_AFTER = {RELOG: timedelta(minutes=2), RESTART: timedelta(minutes=10)}
RESTORE_TRIES = 12
RESTORE_MAX_WAIT = timedelta(hours=1)

LOGIN_RE = re.compile(r"[a-z0-9_]{1,25}")
# Columns of a `players` row that mean the character shouldn't be moved
BUSY = ("indungeon", "inraid", "induel", "inarena", "inravebridge", "intower")
COMBAT_TRAINING = frozenset((
    "attack", "defense", "strength", "health", "magic", "ranged", "healing", "all", "melee",
))
# As in bot/cogs/control.py: the game doesn't answer these when they work, and these move items
SILENT_IDENTIFIERS = frozenset(("observe", "set_player_scale"))
GIFT_IDENTIFIERS = frozenset(("gift_item", "send_item"))

NO_ANSWER = "The game isn't answering right now."
NOT_SENT = "Could not reach the game."
ABSENT = "The helpers with one aren't in the game."
UNREAD = "RavenNest didn't say if it still has it."


class ScrollOutcome(Enum):
    USED = "used"
    NONE_LEFT = "none left"
    BLOCKED = "blocked"  # the game refused or was never asked: no scroll is gone
    UNKNOWN = "unknown"  # no answer, so it may have been used: don't try again


class ScrollKind(Enum):
    RAID = "raid"
    DUNGEON = "dungeon"
    FERRY = "ferry"
    TOWER = "tower"
    EXP = "exp"


@dataclass(frozen=True)
class ScrollResult:
    outcome: ScrollOutcome
    used: int = 0  # how many were certainly used, whatever the outcome
    message: str = ""  # the game's text or ours, fit for chat
    shown: bool = False  # chat already has `message`, from RavenBot or the game
    uncertain: int = 0  # with UNKNOWN, how many more may have been used
    absent: bool = False  # nobody could be asked, as those with a scroll aren't in the game


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    message: str = ""
    shown: bool = False  # chat already has `message`


@dataclass(frozen=True)
class _Scroll:
    """How a scroll is used. Reply keys are those of data/definitions.yaml.

    A reply that is in none of the sets doesn't say what became of the scroll.
    """

    item: str
    identifier: str
    used: frozenset[str]
    none: frozenset[str]
    kept: frozenset[str]
    content: Any = field(default_factory=dict)


# For every scroll: the helper isn't in the game, so another may do
NOT_PLAYING = "not_playing"
KEPT = frozenset(("command_cooldown", "game_not_loaded", "game_not_ready"))

SCROLLS = {
    ScrollKind.RAID: _Scroll(
        "Raid Scroll", "raid_force",
        used=frozenset(("raid_scroll_used", "raid_scroll_used_joined")),
        none=frozenset(("raid_scrolls_missing",)),
        kept=KEPT | {
            "raid_disabled", "raid_scroll_overlap", "raid_scroll_dungeon_overlap", "raid_active",
            "raid_start_failed_dungeon", "raid_start_failed_war", "raid_start_fail_1", "raid_start_failed",
        },
    ),
    ScrollKind.DUNGEON: _Scroll(
        "Dungeon Scroll", "dungeon_force",
        used=frozenset(("dungeon_scroll_used", "dungeon_scroll_used_joined")),
        none=frozenset(("dungeon_scrolls_missing",)),
        kept=KEPT | {
            "dungeon_disabled", "dungeon_scroll_overlap", "dungeon_scroll_raid_overlap", "dungeon_active",
            "dungeon_start_failed_raid", "dungeon_start_failed_war", "dungeon_start_fail_1", "dungeon_start_fail_2",
        },
    ),
    ScrollKind.FERRY: _Scroll(
        "Ferry Scroll", "ferry_boost",
        used=frozenset(("ferry_scroll_used", "ferry_scroll_used_item", "use_item_effects")),
        none=frozenset(("ferry_scroll_none",)),
        # Not item_use_fail (or teleport_fail, with the same text): also said when RavenNest didn't answer
        kept=KEPT | {"use_item_ferry_full", "item_no_effects", "ferry_scroll_boost_active"},
    ),
    ScrollKind.TOWER: _Scroll(
        "Tower Boss Scroll", "tower_command", content="scroll",
        used=frozenset(("tower_scroll_read",)),  # announced, not a reply
        none=frozenset(("tower_scroll_none",)),
        # Not tower_not_ready: also said when RavenNest didn't answer
        kept=KEPT | {"tower_scroll_back", "tower_scroll_not_beaten", "tower_closed_here"},
    ),
}
_REPLIED = [scroll for kind, scroll in SCROLLS.items() if kind is not ScrollKind.TOWER]
EXP_SCROLL = "Exp Multiplier Scroll"
EXP_USED = frozenset(("multiplier_one_scroll_used", "multiplier_many_scrolls_used"))
# Also said when the scrolls were used and brought the multiplier to its limit
EXP_MAXED = "multiplier_maxed"
EXP_MAXED_TEXT = "The maximum multiplier has already been reached."
# Not multiplier_fail_error: also said when RavenNest didn't answer
EXP_REFUSED = KEPT | {NOT_PLAYING, "multiplier_fail_no_scrolls"}


@dataclass(frozen=True)
class _Reply:
    """What came back for a command: a reply (`raw`), nothing, or it was never sent."""

    raw: dict | None = None
    key: str = ""
    text: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    unsent: bool = False


class _Lock:
    """A lock for several event loops: asyncio's works on one."""

    def __init__(self):
        self._guard = threading.Lock()
        self._holder: asyncio.Task | None = None

    def _take(self) -> bool:
        with self._guard:
            # A holder whose loop is closed never gets to release it
            if self._holder is not None and not self._holder.get_loop().is_closed():
                return False
            self._holder = asyncio.current_task()
            return True

    async def acquire(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self._take():
            if deadline is not None and time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    async def __aenter__(self):
        await self.acquire()

    async def __aexit__(self, *_exc):
        self.release()

    def release(self) -> None:
        try:
            task = asyncio.current_task()
        except RuntimeError:
            return  # cleaned up after its loop closed, so the next one just takes it
        with self._guard:
            if self._holder is task:
                self._holder = None


def _id(value: Any) -> str:
    return str(value or "").lower()


def _number(value: Any, default: float = 0) -> float:
    found = re.search(r"\d+(\.\d+)?", str(value))
    return float(found.group()) if found else default


def _idle(row: dict) -> bool:
    return (row.get("training") or "None") in ("None", "Sailing")


def _event_on(kind: ScrollKind, row: dict) -> bool:
    if row.get("started"):
        return True
    return kind is ScrollKind.DUNGEON and (bool(row.get("enemies")) or gate_loading(row))


def _count(helpers: int) -> str:
    return f"{helpers} helper{'' if helpers == 1 else 's'}"


class HelperActions:
    def __init__(self, manager: RFChannelManager, *, session_factory=None, clock: Callable[[], float] = time.time):
        self.manager = manager
        self._session_factory = session_factory
        self._clock = clock
        self._locks: defaultdict[tuple[str, str], _Lock] = defaultdict(_Lock)
        self._locks_guard = threading.Lock()
        self._empty: dict[tuple[str, str], float] = {}  # (character, item) -> when the game said it has none

    @property
    def registry(self) -> HelperRegistry:
        return self.manager.helpers

    def _lock(self, what: str, town_id: str = "") -> _Lock:
        with self._locks_guard:
            return self._locks[what, town_id]

    def _session(self):
        return (self._session_factory or get_async_session)()

    # --- scrolls ---

    async def use_scroll(self, channel: RFChannel, kind: ScrollKind) -> ScrollResult:
        """Have one helper in the town use a scroll, one at a time per town.

        It takes a while when the game doesn't answer: up to about two minutes.
        """
        if kind is ScrollKind.EXP:
            return await self.use_exp_scrolls(channel, 1)
        async with self._lock("scroll", channel.channel_id):
            result = await self._use_scroll(channel, kind)
        logger.info(f"[{channel.channel_name}] {kind.value} scroll: {result.outcome.value} ({result.message})")
        return result

    async def _use_scroll(self, channel: RFChannel, kind: ScrollKind) -> ScrollResult:
        scroll = SCROLLS[kind]
        reason = self._cannot_use(channel)
        if reason:
            return ScrollResult(ScrollOutcome.BLOCKED, message=reason)
        try:
            holders, others = await self._find_holders(channel, scroll.item)
        except StockUnknown as e:
            return ScrollResult(ScrollOutcome.BLOCKED, message=f"{e}.")
        if not holders:
            return replace(self._none_left(scroll.item, others), absent=others == ABSENT)

        before = None
        if kind is not ScrollKind.TOWER:
            before = await self._look(channel, kind)
            if before is None:
                return ScrollResult(ScrollOutcome.BLOCKED, message=NO_ANSWER)
            if kind is not ScrollKind.FERRY and _event_on(kind, before):
                return ScrollResult(ScrollOutcome.BLOCKED, message=f"There is already an active {kind.value}.")

        for char, item in holders[:MAX_SCROLL_TRIES]:
            sent_at = self._clock()
            send = self._send_tower_scroll if kind is ScrollKind.TOWER else self._send
            reply = await send(channel, char, scroll.identifier, scroll.content)
            if reply.unsent:
                return ScrollResult(ScrollOutcome.BLOCKED, message=NOT_SENT)
            if reply.key in scroll.none:
                logger.info(f"[{channel.channel_name}] {char.label} has no {scroll.item} after all")
                self._empty[char.char_id, item.item_id] = self._clock()
                continue
            if reply.key == NOT_PLAYING:
                others = others or ABSENT
                continue
            if reply.key in scroll.kept:
                return ScrollResult(ScrollOutcome.BLOCKED, message=reply.text)
            # From here on the scroll is gone, or may be
            self.registry.track_item_use(char.char_id, item.item_id, 1)
            if reply.key not in scroll.used and not await self._took_effect(channel, kind, before, sent_at):
                logger.warning(f"[{channel.channel_name}] Can't tell if {char.label} used a {scroll.item}: {reply}")
                return ScrollResult(
                    ScrollOutcome.UNKNOWN, uncertain=1,
                    message=f"The game didn't say if the {scroll.item} was used, so it may be gone.",
                )
            self._note_event_scroll(channel, kind, sent_at)
            if reply.key not in scroll.used:
                return ScrollResult(ScrollOutcome.USED, 1, f"Used a {scroll.item}.")
            shown = kind is ScrollKind.TOWER or await self._show(channel, reply)
            return ScrollResult(ScrollOutcome.USED, 1, reply.text, shown=shown)

        if len(holders) > MAX_SCROLL_TRIES:
            return ScrollResult(ScrollOutcome.BLOCKED, message=f"Could not find a helper with a {scroll.item}.")
        return self._none_left(scroll.item, others)

    @staticmethod
    def _none_left(item: str, others: str) -> ScrollResult:
        """Nobody has one. `others` is why that isn't certain."""
        if others:
            return ScrollResult(ScrollOutcome.BLOCKED, message=others)
        return ScrollResult(ScrollOutcome.NONE_LEFT, message=f"No helper here has a {item} left.")

    async def _find_holders(
        self, channel: RFChannel, item_name: str, count: int = 1,
    ) -> tuple[list[tuple[HelperCharacter, HelperItem]], str]:
        """`_holders`, but if they have fewer than `count` because some aren't in the game, by who is in it now.

        The registry looks once a minute at an answer up to two old, so after a restart it misses many.
        """
        holders, others = self._holders(channel, item_name)
        if others != ABSENT or sum(item.amount for _, item in holders) >= count:
            return holders, others
        rows = await self._players(channel)
        return (holders, NO_ANSWER) if rows is None else self._holders(channel, item_name, rows)

    def _holders(
        self, channel: RFChannel, item_name: str, rows: dict[str, dict] | None = None,
    ) -> tuple[list[tuple[HelperCharacter, HelperItem]], str]:
        """The helpers in the town who can use this item, in the order to ask them: at random,
        but first those the game shows. And why there may be more of it, or "".

        Args:
            rows: Who is in the game (`_players`), by default those the registry last saw there.

        Raises:
            StockUnknown: What the town's helpers have isn't known.
        """
        here = self.registry.town_characters(channel.channel_id)
        if rows is not None:
            here = [replace(c, in_game=c.char_id in rows) for c in here]
        # Two characters of an account can't both be in a town
        playing = {c.twitch_id: c.char_id for c in here if c.in_game}
        holders = []
        others = "The items of some helpers aren't known yet." if any(c.read_at is None for c in here) else ""
        for char in here:
            item = next((i for i in char.items if i.name == item_name and i.amount > 0), None)
            if char.read_at is None or item is None:
                continue
            if char.in_game is False or playing.get(char.twitch_id, char.char_id) != char.char_id:
                others = ABSENT
                continue
            holders.append((char, item))
        random.shuffle(holders)
        holders.sort(key=lambda h: (self._was_empty(*h), not h[0].in_game))
        return holders, others

    def _was_empty(self, char: HelperCharacter, item: HelperItem) -> bool:
        return self._clock() - self._empty.get((char.char_id, item.item_id), 0) < EMPTY_SECONDS

    def _cannot_use(self, channel: RFChannel) -> str:
        """Why the town can't use a scroll now, or ""."""
        if self._is_down(channel):
            return "The game is restarting."
        if channel.sub_event == RFChannelSubEvent.DUNGEON_PREPARE:
            return "The game is preparing a dungeon."
        return ""

    async def _look(self, channel: RFChannel, kind: ScrollKind) -> dict | None:
        """The row that shows what a scroll does, or None if the game doesn't answer."""
        return await channel.get_one_row(kind.value, fresh=True)

    async def _took_effect(
        self, channel: RFChannel, kind: ScrollKind, before: dict | None, sent_at: float,
    ) -> bool | None:
        """Whether the game shows the effect of a scroll it didn't confirm. False and None: can't tell."""
        if before is None:
            return None

        def boost(row: dict) -> float:
            row = row.get("boost") or {}
            return float(row.get("remainingtime") or 0) if row.get("isactive") else 0

        async def check() -> bool | None:
            row = await self._look(channel, kind)
            if row is None:
                return None
            if kind is ScrollKind.FERRY:
                started = boost(row) > boost(before) + 1
            else:
                started = _event_on(kind, row) or (row.get("count") or 0) > (before.get("count") or 0)
            if started:
                return True
            return False if self._clock() >= sent_at + REPLY_TIMEOUT + SETTLE_GRACE_SECONDS else None

        return await self._poll(check, sent_at + SETTLE_SECONDS)

    def _note_event_scroll(self, channel: RFChannel, kind: ScrollKind, sent_at: float) -> None:
        """Count a raid or dungeon scroll for the town's stream quests.

        The town counts them from the game's messages, and a reply to `_send` isn't among those.
        """
        if kind in (ScrollKind.RAID, ScrollKind.DUNGEON):
            uses = channel.scroll_uses
            if not (uses and uses[-1] >= sent_at):
                uses.append(self._clock())

    async def _send_tower_scroll(self, channel: RFChannel, char: HelperCharacter, identifier: str, content) -> _Reply:
        """Send `!tower scroll`, which the game only answers if it doesn't work. Else it announces it."""
        names = {char.login, char.name.lower()}
        announced: list[_Reply] = []

        def listen(message) -> None:
            reply = self._parse(channel, message)
            if reply.key == "tower_scroll_read" and str(reply.args.get("player")).lower() in names:
                announced.append(reply)

        async def check() -> _Reply | None:
            return announced[0] if announced else None

        # Called on the main loop, which may not be this one, so this looks rather than waits
        channel.ravenfall_message_listeners.append(listen)
        sending = asyncio.create_task(self._send(channel, char, identifier, content))
        try:
            while not sending.done() and not announced:
                await asyncio.wait({sending}, timeout=0.2)
            if announced:
                return announced[0]
            reply = sending.result()
            if reply.unsent or reply.raw is not None:
                return reply
            return await self._poll(check, self._clock() + POLL_SECONDS) or reply
        finally:
            sending.cancel()
            channel.ravenfall_message_listeners.remove(listen)

    async def exp_stock(self, wanted: int = EXP_LIMIT) -> tuple[int, str]:
        """How many scrolls `use_exp_scrolls` can use now, and why there may be more, or "".

        It asks the games who is in them only if it finds fewer than `wanted`.
        """
        count, problem = 0, ""
        for town in self._bot_towns():
            reason = self._cannot_use(town)
            if not reason:
                try:
                    holders, reason = await self._find_holders(town, EXP_SCROLL, wanted - count)
                    count += sum(item.amount for _, item in holders)
                except StockUnknown as e:
                    reason = f"{e}."
            problem = problem or reason
        return count, problem

    def _bot_towns(self) -> list[RFChannel]:
        return [c for c in self.manager.channels if c.helper_commands == BOT]

    async def use_exp_scrolls(self, channel: RFChannel, count: int) -> ScrollResult:
        """Use this many exp scrolls, of the helpers in any town the bot commands, `channel`'s first.

        `used` is always what was certainly used, also when it isn't all of them. It never uses
        more than `count`: once it can't tell how many were used, it stops.
        """
        async with self._lock("exp"):
            result = await self._use_exp(channel, count)
        logger.info(
            f"{count} exp scrolls: {result.outcome.value}, {result.used} used"
            f"{f', {result.uncertain} uncertain' if result.uncertain else ''} ({result.message})"
        )
        return result

    async def _use_exp(self, channel: RFChannel, count: int) -> ScrollResult:
        towns = sorted(self._bot_towns(), key=lambda c: c is not channel)
        used = failed = 0
        multiplier = 0.0
        problem = ""  # why not every helper could be asked

        def result(outcome: ScrollOutcome, message: str = "", uncertain: int = 0) -> ScrollResult:
            if used:
                now = f"Used {used} exp scroll{'' if used == 1 else 's'}. The multiplier is now at {multiplier:g}."
                message = f"{now} {message}".strip()
            return ScrollResult(outcome, used, message, uncertain=uncertain)

        if count <= 0:
            return result(ScrollOutcome.BLOCKED, "There is nothing to use.")
        for town in towns:
            reason = self._cannot_use(town)
            if reason:
                problem = problem or reason
                continue
            try:
                holders, others = await self._find_holders(town, EXP_SCROLL, count - used)
            except StockUnknown as e:
                problem = problem or f"{e}."
                continue
            problem = problem or others
            if not holders:
                continue
            before = await self._multiplier(town)
            if before is None:
                problem = problem or NO_ANSWER
                continue
            # The town may not have heard yet of what was just used in another
            multiplier = max(multiplier, before)
            for char, item in holders:
                ask = min(count - used, item.amount, int(EXP_LIMIT - multiplier))
                if ask <= 0:
                    return result(ScrollOutcome.BLOCKED, EXP_MAXED_TEXT)
                sent_at = self._clock()
                reply = await self._send(town, char, "use_exp_scroll", ask)
                if reply.unsent:
                    problem = problem or NOT_SENT
                    break
                if reply.key in EXP_USED:
                    now_used = int(_number(reply.args.get("scrollCount"), 1))
                    self.registry.track_item_use(char.char_id, item.item_id, now_used)
                    used += now_used
                    multiplier = max(multiplier + now_used, _number(reply.args.get("multiplier")))
                    if used >= count:
                        return result(ScrollOutcome.USED)
                    if now_used < ask and multiplier < EXP_LIMIT:
                        problem = problem or "Some of the helpers' exp scrolls couldn't be used."
                    continue
                if reply.key in EXP_REFUSED:
                    failed += 1
                    if reply.key == "multiplier_fail_no_scrolls":
                        self._empty[char.char_id, item.item_id] = self._clock()
                    else:
                        problem = problem or reply.text
                    if failed >= MAX_SCROLL_TRIES:
                        problem = problem or f"Could not find a helper with an {EXP_SCROLL}."
                        return result(ScrollOutcome.BLOCKED, problem)
                    continue

                # The multiplier goes up by one with each scroll
                maxed = reply.key == EXP_MAXED
                wait = REPLY_TIMEOUT if maxed else EXP_SETTLE_SECONDS
                now = await self._raised_multiplier(town, multiplier + ask, sent_at + REPLY_TIMEOUT + wait, once=maxed)
                raised = 0 if now is None else min(ask, max(0, round(now - multiplier)))
                settled = raised == ask or (now is not None and (maxed or (raised and now >= EXP_LIMIT)))
                if not settled:
                    self.registry.track_item_use(char.char_id, item.item_id, ask)
                    logger.warning(f"[{town.channel_name}] Can't tell if {char.label} used {ask} exp scrolls: {reply}")
                    return result(
                        ScrollOutcome.UNKNOWN, uncertain=ask,
                        message=f"The game didn't say if {ask} more {'was' if ask == 1 else 'were'} used.",
                    )
                self.registry.track_item_use(char.char_id, item.item_id, raised)
                used += raised
                multiplier = max(multiplier, now)
                if used >= count:
                    return result(ScrollOutcome.USED)
                if maxed or now >= EXP_LIMIT:
                    return result(ScrollOutcome.BLOCKED, EXP_MAXED_TEXT)
        if used and multiplier >= EXP_LIMIT:
            problem = EXP_MAXED_TEXT
        if not towns:
            problem = "The bot commands no town's helpers."
        if problem:
            return result(ScrollOutcome.BLOCKED, problem)
        return result(ScrollOutcome.NONE_LEFT, "The helpers have no more exp scrolls." if used else
                      "The helpers have no exp scrolls.")

    async def _multiplier(self, channel: RFChannel) -> float | None:
        row = await channel.get_one_row("multiplier", fresh=True)
        if row is None:
            return None
        return max(1.0, float(row.get("multiplier") or 1)) if row.get("active") else 1.0

    async def _raised_multiplier(self, channel: RFChannel, goal: float, until: float, once: bool) -> float | None:
        """The multiplier once it has reached `goal`, or what it is in the end. None if the game didn't say."""
        last: float | None = None

        async def check() -> float | None:
            nonlocal last
            now = await self._multiplier(channel)
            last = last if now is None else now
            return now if now is not None and (once or now >= goal) else None

        await self._poll(check, until)
        return last

    # --- in and out of towns ---

    async def join(self, char: HelperCharacter, channel: RFChannel | None = None) -> ActionResult:
        """Put a helper in a town, by default the one it was last in."""
        channel = channel or self._town(char.town_id)
        if channel is None:
            return ActionResult(False, f"{char.label} isn't in one of the bot's towns.")
        if self._is_down(channel):
            return ActionResult(False, "The game is restarting.")
        async with self._lock("members", channel.channel_id):
            problem = (await self._put_in(channel, [char]))[char.char_id]
        if problem:
            return ActionResult(False, f"{char.label} didn't join: {problem}")
        return ActionResult(True, f"{char.label} is in {channel.channel_name}.")

    async def leave(self, char: HelperCharacter) -> ActionResult:
        """Take a helper out of its town, to stay out."""
        channel = self._town(char.town_id)
        if channel is None:
            return ActionResult(False, f"{char.label} isn't in one of the bot's towns.")
        async with self._lock("members", channel.channel_id):
            # Also if it's out already, after a relog that failed
            await self._forget_leaver(char.char_id)
            left, problem, _sent = await self._take_out(channel, char)
        if not left:
            return ActionResult(False, f"{char.label} didn't leave: {problem}")
        return ActionResult(True, f"{char.label} left {channel.channel_name}.")

    async def relog_random(self, channel: RFChannel) -> ActionResult:
        """Take a random helper out and put it back, which has the game read it from RavenNest again."""
        async with self._lock("members", channel.channel_id):
            char, problem = await self._leave_for(channel, RELOG)
            if char is None:
                return ActionResult(False, problem)
            for attempt in range(RELOG_JOINS):
                await asyncio.sleep(RELOG_PAUSE)
                if self._is_down(channel) or (attempt and await self._moved(char.char_id, channel.channel_id)):
                    break
                problem = (await self._put_in(channel, [char]))[char.char_id]
                if not problem:
                    return ActionResult(True, f"{char.label} left and rejoined.")
                logger.warning(f"[{channel.channel_name}] {char.label} didn't rejoin: {problem}")
        return ActionResult(False, f"{char.label} left but hasn't rejoined yet. The bot will keep trying.")

    async def leave_random(self, channel: RFChannel) -> ActionResult:
        """Take a random helper out before a restart. `undo_leaves` puts it back."""
        lock = self._lock("members", channel.channel_id)
        # A restart doesn't wait for a relog, whose helper comes back after it
        if not await lock.acquire(timeout=REPLY_TIMEOUT):
            return ActionResult(False, "Another helper is joining or leaving.")
        try:
            char, problem = await self._leave_for(channel, RESTART, spare_owner=True)
        finally:
            lock.release()
        return ActionResult(False, problem) if char is None else ActionResult(True, f"{char.label} left.")

    async def undo_leaves(self, channel: RFChannel) -> ActionResult:
        """Put back everyone the bot took out of the town. `restore_leavers` tries again with the rest."""
        if not self.registry.loaded:  # they'd all seem to be no longer helpers
            return ActionResult(False, "The helper accounts aren't loaded yet.")
        async with self._lock("members", channel.channel_id):
            try:
                rows = await self._leavers(channel.channel_id)
            except Exception:
                logger.error("Couldn't read which helpers left", exc_info=True)
                return ActionResult(False, "Couldn't read which helpers left.")
            if not rows:
                return ActionResult(True, "No helper has to come back.")
            chars = [c for c in [await self._to_restore(row) for row in rows] if c is not None]
            problems = await self._put_in(channel, chars)
            again = [c for c in chars if problems[c.char_id] not in ("", UNREAD)]
            if again:
                problems |= await self._put_in(channel, again)
            out = [c for c in chars if problems[c.char_id]]
            for char in out:
                logger.warning(f"[{channel.channel_name}] {char.label} hasn't come back: {problems[char.char_id]}")
                row = next(r for r in rows if r.char_id == char.char_id)
                await self._save_leaver(row, tries=row.tries, wait=timedelta(minutes=1))
        if out:
            return ActionResult(False, f"{_count(len(out))} couldn't rejoin yet. The bot will keep trying.")
        return ActionResult(True, f"{_count(len(chars))} rejoined.")

    async def restore_leavers(self) -> ActionResult:
        """Put back helpers that were left out, because a rejoin failed or the bot stopped meanwhile.

        Call it at startup and every minute or so. Without anyone due it only reads the database.
        """
        if not self.registry.loaded:
            return ActionResult(False, "The helper accounts aren't loaded yet.")
        try:
            towns = {row.town_id for row in await self._leavers() if self._is_due(row)}
        except Exception:
            logger.error("Couldn't read which helpers left", exc_info=True)
            return ActionResult(False, "Couldn't read which helpers left.")
        back = 0
        for channel in [c for c in map(self._town, towns) if c is not None]:
            if self._is_down(channel) or channel.channel_post_restart_lock.locked():
                continue
            async with self._lock("members", channel.channel_id):
                try:
                    back += await self._restore_town(channel)
                except Exception:
                    logger.error(f"[{channel.channel_name}] Couldn't put its helpers back", exc_info=True)
        return ActionResult(True, f"{_count(back)} rejoined.")

    async def _restore_town(self, channel: RFChannel) -> int:
        present = await self._players(channel)
        if present is None:
            return 0  # this isn't one of the tries
        chars = []
        rows = {row.char_id: row for row in await self._leavers(channel.channel_id)}
        for row in rows.values():
            if not self._is_due(row):
                continue
            char = await self._to_restore(row)
            if char is None:
                continue
            if char.char_id in present:
                await self._forget_leaver(char.char_id)
            elif row.tries >= RESTORE_TRIES:
                logger.error(f"[{channel.channel_name}] Giving up on {char.label}, which left {row.left_at} UTC")
                await self._forget_leaver(char.char_id)
            elif char.read_at is not None:
                wait = min(timedelta(minutes=2 ** row.tries), RESTORE_MAX_WAIT)
                if await self._save_leaver(row, tries=row.tries + 1, wait=wait):
                    chars.append(char)
        problems = await self._put_in(channel, chars) if chars else {}
        for char in chars:
            if problems[char.char_id]:
                logger.warning(f"[{channel.channel_name}] {char.label} didn't rejoin: {problems[char.char_id]}")
                if problems[char.char_id] == UNREAD:  # no join was sent, so this wasn't one of the tries either
                    row = rows[char.char_id]
                    await self._save_leaver(row, tries=row.tries, wait=timedelta(minutes=2))
            else:
                logger.info(f"[{channel.channel_name}] {char.label} is back")
        return sum(not problem for problem in problems.values())

    async def _to_restore(self, row: HelperLeaver) -> HelperCharacter | None:
        """Who a saved leaver is, or None, and forgotten, if it shouldn't come back."""
        char = self._character(row.char_id)
        if char is None:
            reason = "is no longer a helper"
        elif await self._moved(row.char_id, row.town_id):
            reason = "is in another town now"
        else:
            return char
        logger.info(f"Not putting {char.label if char else row.char_id} back: it {reason}")
        await self._forget_leaver(row.char_id)
        return None

    async def _moved(self, char_id: str, town_id: str) -> bool:
        """Whether someone has put a character in another town since it left this one."""
        char = self._character(char_id)
        if char is None or char.town_id != town_id:
            return True
        for other in self.manager.channels:
            if other.channel_id != town_id and not self._is_down(other):
                rows = _by_id(await other.get_players())
                if rows and char_id in rows:
                    return True
        return False

    async def _leave_for(
        self, channel: RFChannel, reason: str, *, spare_owner: bool = False,
    ) -> tuple[HelperCharacter | None, str]:
        """Take out a random helper that can come back. Returns it, or why nobody left."""
        if self._is_down(channel):
            return None, "The game is restarting."
        rows = await self._players(channel)
        if rows is None:
            return None, NO_ANSWER
        owner_id = str(get_settings().owner_twitch_id or "") if spare_owner else ""
        choices = [
            c for c in self._random_ones(channel) if c.char_id in rows and c.twitch_id != owner_id
            and not _idle(rows[c.char_id]) and not any(rows[c.char_id].get(column) for column in BUSY)
            and not self._join_problem(c, {})
        ]
        if not choices:
            return None, "No helper can leave right now."
        char, problem = await self._still_there(random.choice(choices))
        if problem:
            return None, f"{char.label} stays, as it couldn't rejoin: {problem}"
        now = self._now()
        # Before it leaves, so that it's put back even if the bot stops here
        row = HelperLeaver(char_id=char.char_id, town_id=channel.channel_id, reason=reason, left_at=now, tries=0)
        if not await self._save_leaver(row, tries=0, wait=RESTORE_AFTER[reason]):
            return None, "Couldn't save who is leaving, so nobody left."
        left, problem, sent = await self._take_out(channel, char)
        if left:
            return char, ""
        if not sent:
            await self._forget_leaver(char.char_id)
        # Else it may still leave, so `restore_leavers` has a look at it later
        return None, f"{char.label} didn't leave: {problem}"

    async def _take_out(self, channel: RFChannel, char: HelperCharacter) -> tuple[bool, str, bool]:
        """Send a leave and wait for it to show: whether it did, why not, and whether it was sent."""
        rows = await self._players(channel)
        if rows is None:
            return False, NO_ANSWER, False
        # The game finds the player by account, so it could be another of its characters
        if char.char_id not in rows:
            return False, "it isn't in the game.", False
        if not await self._send_only(channel, char, "leave"):
            return False, NOT_SENT, False

        async def check() -> bool | None:
            rows = await self._players(channel)
            return True if rows is not None and char.char_id not in rows else None

        left = await self._poll(check, self._clock() + CONFIRM_SECONDS)
        return bool(left), "" if left else "the game still shows it.", True

    async def _put_in(self, channel: RFChannel, chars: list[HelperCharacter]) -> dict[str, str]:
        """Send joins and wait for them to show. Returns why each isn't in the game, "" for those that are."""
        rows = await self._players(channel)
        if rows is None:
            return {c.char_id: NO_ANSWER for c in chars}
        problems: dict[str, str] = {}
        waiting: set[str] = set()
        accounts: set[str] = set()  # whose join was sent
        unread = 0
        for char in chars:
            char = self._character(char.char_id) or char  # its name may have changed since
            problem = "" if char.char_id in rows else self._join_problem(char, rows)
            if char.twitch_id in accounts:
                problem = "another character of its account is joining."
            if not problem and char.char_id not in rows:
                if unread < JOIN_READ_FAILURES:
                    char, problem = await self._still_there(char)
                    unread += problem == UNREAD
                else:
                    problem = UNREAD
            problems[char.char_id] = problem
            if char.char_id in rows or problem:
                continue
            if waiting:
                await asyncio.sleep(SEND_GAP)
            if await self._send_only(channel, char, "join"):
                waiting.add(char.char_id)
                accounts.add(char.twitch_id)
                problems[char.char_id] = "the game doesn't show it."
            else:
                problems[char.char_id] = NOT_SENT

        async def check() -> bool | None:
            rows = await self._players(channel)
            for char_id in waiting & (rows or {}).keys():
                waiting.discard(char_id)
                problems[char_id] = ""
            return None if waiting else True

        if waiting:
            await self._poll(check, self._clock() + CONFIRM_SECONDS)
        for char_id, problem in problems.items():
            if not problem:
                await self._forget_leaver(char_id)
        return problems

    def _join_problem(self, char: HelperCharacter, rows: dict[str, dict]) -> str:
        """Why a join mustn't be sent for a character, or ""."""
        if char.read_at is None or not char.twitch_id.isdigit() or not LOGIN_RE.fullmatch(char.login):
            return "its account hasn't been read from RavenNest."
        if any(c.char_id in rows for c in self.registry.characters(twitch_id=char.twitch_id) if c != char):
            return "another character of its account is in the town."
        return ""

    async def _still_there(self, char: HelperCharacter) -> tuple[HelperCharacter, str]:
        """The character as RavenNest has it now, and why it mustn't join, or "".

        RavenNest creates a character for a join with a number that the account doesn't have.
        """
        if self._clock() - (char.read_at or 0) <= JOIN_READ_MAX_AGE:
            return char, ""
        mark = self.registry.mark()
        read = await read_account(self.manager.rfapi, char.twitch_id, timeout=JOIN_READ_TIMEOUT)
        self.registry.apply_read(char.twitch_id, read.characters, mark=mark, complete=not read.errors)
        found = next((c for c in read.characters if c.char_id == char.char_id), None)
        if found is not None:
            return found, ""
        # No characters at all is also what a failed read looks like
        failed = read.errors or not read.characters
        return char, UNREAD if failed else "RavenNest doesn't have it anymore."

    # --- the leavers table ---

    async def _leavers(self, town_id: str | None = None) -> list[HelperLeaver]:
        async with self._session() as session:
            rows = await load_helper_leavers(session)
        return [row for row in rows if town_id is None or row.town_id == town_id]

    async def _save_leaver(self, row: HelperLeaver, *, tries: int, wait: timedelta) -> bool:
        try:
            async with self._session() as session:
                await save_helper_leaver(session, HelperLeaver(
                    char_id=row.char_id, town_id=row.town_id, reason=row.reason, left_at=row.left_at,
                    tries=tries, next_try_at=self._now() + wait,
                ))
            return True
        except Exception:
            logger.error("Couldn't save which helper left", exc_info=True)
            return False

    async def _forget_leaver(self, char_id: str) -> None:
        """It's back. If this fails, `restore_leavers` finds it in the game later."""
        try:
            async with self._session() as session:
                await delete_helper_leaver(session, char_id)
        except Exception:
            logger.error("Couldn't delete a helper that is back", exc_info=True)

    def _is_due(self, row: HelperLeaver) -> bool:
        return row.next_try_at <= self._now()

    # --- commands for a whole town ---

    async def sail_all(self, channel: RFChannel) -> ActionResult:
        """Have the helpers without a training board the ferry."""
        def wanted(row: dict) -> bool:
            busy = row.get("sailing") or row.get("away") or any(row.get(column) for column in BUSY)
            return _idle(row) and not busy

        async def sail(char: HelperCharacter, row: dict) -> bool:
            if row.get("resting"):
                await self._send(channel, char, "onsen_leave", timeout=SILENT_TIMEOUT)
            # Waiting for the replies keeps them out of chat
            return not (await self._send(channel, char, "ferry_enter", timeout=SILENT_TIMEOUT)).unsent

        return await self._for_each(channel, wanted, sail, "sent sailing")

    async def raid_all(self, channel: RFChannel) -> ActionResult:
        """Turn on auto raid for the helpers in combat training."""
        def wanted(row: dict) -> bool:
            fights = (row.get("training") or "").lower() in COMBAT_TRAINING
            return fights and (row.get("autojoin") or {}).get("raid") == 0

        async def raid(char: HelperCharacter, _row: dict) -> bool:
            # Its reply has to reach the bot, which saves who has auto raid on
            return await self._send_only(channel, char, "raid_auto", "on")

        return await self._for_each(channel, wanted, raid, "set to auto raid")

    async def _for_each(
        self, channel: RFChannel, wanted: Callable[[dict], bool],
        send: Callable[[HelperCharacter, dict], Awaitable[bool]], done: str,
    ) -> ActionResult:
        if self._is_down(channel):
            return ActionResult(False, "The game is restarting.")
        rows = await self._players(channel)
        if rows is None:
            return ActionResult(False, NO_ANSWER)
        sent = 0
        for char in self.registry.characters():
            if char.char_id in rows and wanted(rows[char.char_id]):
                if not await send(char, rows[char.char_id]):
                    return ActionResult(False, f"{NOT_SENT} {_count(sent)} {done}.")
                sent += 1
                await asyncio.sleep(SEND_GAP)
        return ActionResult(True, f"{_count(sent)} {done}.")

    async def join_all(self, channel: RFChannel) -> ActionResult:
        """Put the town's helpers that aren't in the game back in."""
        if self._is_down(channel):
            return ActionResult(False, "The game is restarting.")
        async with self._lock("members", channel.channel_id):
            rows = await self._players(channel)
            if rows is None:
                return ActionResult(False, NO_ANSWER)
            # The game has one character of an account at most, so not another of those in it
            playing = {c.twitch_id for c in self.registry.characters() if c.char_id in rows}
            chars = [c for c in _one_per_account(self._random_ones(channel)) if c.twitch_id not in playing]
            problems = await self._put_in(channel, chars) if chars else {}
        out = [c for c in chars if problems[c.char_id]]
        for char in out:
            logger.warning(f"[{channel.channel_name}] {char.label} didn't join: {problems[char.char_id]}")
        message = f"{_count(len(chars) - len(out))} joined."
        if out:
            message += f" {len(out)} didn't."
        return ActionResult(not out, message)

    # --- saying commands ---

    async def ask_multiplier(self, channel: RFChannel) -> ActionResult:
        """Have a helper say `!multiplier`, whose answer shows in chat."""
        return await self.say(channel, f"{channel.ravenbot_prefixes[0]}multiplier")

    async def say(self, channel: RFChannel, text: str, login: str | None = None) -> ActionResult:
        """Have a helper in the town give a game command `!control` allows, by default any of them.

        `ok` means that the game answered, also if it said no.
        """
        prefix = next((p for p in channel.ravenbot_prefixes if p and text.strip().startswith(p)), None)
        if prefix is None:
            return ActionResult(False, "Helpers can only give game commands.")
        if self._is_down(channel):
            return ActionResult(False, "The game is restarting.")
        rows = await self._players(channel)
        if rows is None:
            return ActionResult(False, NO_ANSWER)
        login = login.strip().lstrip("@").lower() if login else None
        char = next((
            c for c in self.registry.characters()
            if c.char_id in rows and (c.login == login if login else not self._never_random(c))
        ), None)
        if char is None:
            return ActionResult(False, f"{login or 'No helper'} is not in {channel.channel_name}.")

        names = {str(row["name"]).strip().lower() for row in rows.values() if row.get("name")}
        try:
            async with self._session() as session:
                senders = await get_channel_sender_map(session, channel.channel_id, names, safe=True)
        except Exception:
            logger.warning("Couldn't load the town's players", exc_info=True)
            senders = {}
        owners = {a.login for a in self.registry.accounts()} | {(get_settings().owner_twitch_username or "").lower()}
        try:
            command = translate("!" + text.strip()[len(prefix):], TranslateContext(
                owner_characters=owners - {""}, players_in_town=names, find_user=lambda name: senders.get(name.lower()),
            ))
        except CommandRefused as e:
            return ActionResult(False, str(e))

        sender = None
        if command.sender_name and command.sender_name.lower() != char.login:
            # Aimed at another player, who goes in the sender's place
            sender = await get_sender_str(channel, command.sender_name.lower(), safe=True)
        silent = command.identifier in SILENT_IDENTIFIERS
        async with AsyncExitStack() as stack:
            if command.identifier in GIFT_IDENTIFIERS:
                try:
                    await stack.enter_async_context(gift_lock(channel))
                except RuntimeError:  # held on another event loop, which an asyncio lock can't wait for
                    return ActionResult(False, "A gift is being sent in the town. Try again in a moment.")
            reply = await self._send(
                channel, char, command.identifier, command.content,
                timeout=SILENT_TIMEOUT if silent else REPLY_TIMEOUT, sender=sender,
            )
        if reply.unsent:
            return ActionResult(False, NOT_SENT)
        if reply.raw is None:
            return ActionResult(silent, "" if silent else "Ravenfall did not respond in time.")
        return ActionResult(reply.key != NOT_PLAYING, reply.text, shown=await self._show(channel, reply))

    # --- who and where ---

    def _town(self, town_id: str | None) -> RFChannel | None:
        return next((c for c in self.manager.channels if c.channel_id == town_id), None)

    def _is_down(self, channel: RFChannel) -> bool:
        return channel.is_restarting() or channel in self.manager.town_shutdown.held

    def _character(self, char_id: str) -> HelperCharacter | None:
        return next((c for c in self.registry.characters() if c.char_id == char_id), None)

    def _never_random(self, char: HelperCharacter) -> bool:
        account = self.registry.account(char.twitch_id)
        return char.login in NEVER_RANDOM_LOGINS or account is None or account.never_random

    def _random_ones(self, channel: RFChannel) -> list[HelperCharacter]:
        return [c for c in self.registry.characters(town_id=channel.channel_id) if not self._never_random(c)]

    async def _players(self, channel: RFChannel) -> dict[str, dict] | None:
        """The town's `players` rows as they are now, by character id. None if the game doesn't answer."""
        return _by_id(await channel.get_players(fresh=True))

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), UTC).replace(tzinfo=None)

    async def _poll[T](self, check: Callable[[], Awaitable[T | None]], until: float) -> T | None:
        """Call `check` until it gives something other than None, at least once."""
        while True:
            found = await check()
            if found is not None or self._clock() >= until:
                return found
            await asyncio.sleep(POLL_SECONDS)

    # --- the game ---

    async def _sender(self, channel: RFChannel, char: HelperCharacter) -> dict[str, Any]:
        """A helper as RavenBot would send it, never with any role."""
        try:
            seen = await get_sender_str(channel, char.login, safe=True)
        except Exception:
            logger.warning("Couldn't load a helper's sender data", exc_info=True)
            seen = {}
        if str(seen.get("PlatformId")) != char.twitch_id:
            seen = {}  # someone else, or nobody has seen it chat yet
        # The game copies these onto the player, so what it was last seen with stays
        return SenderBuilder(
            char.login,
            display_name=seen.get("DisplayName") or char.login,
            color=seen.get("Color") or "#7F7F7F",
            platform_id=char.twitch_id,
            is_subscriber=bool(seen.get("IsSubscriber")),
            is_vip=bool(seen.get("IsVip")),
            sub_tier=seen.get("SubTier") or 0,
            identifier=str(char.index),
        ).build()

    async def _send(
        self, channel: RFChannel, char: HelperCharacter, identifier: str, content: Any = None,
        *, timeout: int = REPLY_TIMEOUT, sender: dict | None = None,
    ) -> _Reply:
        """Send a command and wait for its reply, which neither chat nor the town's message handling gets."""
        message = RavenBotMessageBuilder(
            sender or await self._sender(channel, char), identifier, {} if content is None else content,
        ).build()
        response = await channel.link.send_to_game_and_wait(message, timeout=timeout)
        if not response.get("success"):
            return _Reply(unsent=self._was_not_sent(channel, response))
        if response.get("timeout") or not response.get("responses"):
            return _Reply()
        return self._parse(channel, response["responses"][0])

    async def _send_only(self, channel: RFChannel, char: HelperCharacter, identifier: str, content: Any = None) -> bool:
        """Send a command whose reply goes the usual way, to the bot and chat. False if it certainly wasn't sent."""
        message = RavenBotMessageBuilder(
            await self._sender(channel, char), identifier, {} if content is None else content,
        ).build()
        link = channel.link
        response = await (link.send_join(message) if identifier == "join" else link.send_to_game(message))
        return bool(response.get("success")) or not self._was_not_sent(channel, response)

    @staticmethod
    def _was_not_sent(channel: RFChannel, response: dict) -> bool:
        """Whether a failed call left the message unsent. One that broke off may have been sent."""
        error = str(response.get("error") or "")
        logger.error(f"[{channel.channel_name}] Could not talk to Ravenfall: {error}")
        return "Failed to connect to middleman API" not in error or "Cannot connect to host" in error

    @staticmethod
    def _parse(channel: RFChannel, message: dict) -> _Reply:
        text, args = message.get("Format") or "", [decode_obscured(arg) for arg in message.get("Args") or []]
        match = channel.rfloc.identify_string(text)
        named: dict[str, Any] = {}
        if match is not None:
            try:
                named = match.extract_args(text, args)
            except (ValueError, IndexError):
                logger.warning(f"Couldn't read the arguments of {text!r}")
        return _Reply(
            raw=message, key=match.key if match else "", args=named,
            text=channel.rfloc.translate_string(text, args, match).strip(),
        )

    @staticmethod
    async def _show(channel: RFChannel, reply: _Reply) -> bool:
        """Have the town's RavenBot post a reply. The hosted one didn't see the command, so there the bot does."""
        if not reply.text or reply.raw is None:
            return False
        if channel.link.hosted:
            return await channel.say_game_answer(reply.raw, reply.text)
        message = {**reply.raw, "CorrelationId": None, "Format": reply.text, "Args": []}
        return bool((await channel.link.send_to_ravenbot(json.dumps(message))).get("success"))


def multichat_scroll_use(
    registry: HelperRegistry, town_id: str, match: TranslatedString | None, message: RavenfallMessage,
) -> None:
    """Take a scroll that multichat had a helper use off the registry's count, if `message` is the game saying so.

    The reply names the player it's for. Without a helper it fits, the next read shows the use.
    Tower scrolls are announced by name, not replied to, so they always wait for that.
    """
    if match is None:
        return
    count = 1
    if match.key in EXP_USED:
        item_name = EXP_SCROLL
        try:
            count = int(_number(match.extract_args(message["Format"], message["Args"]).get("scrollCount"), 1))
        except (ValueError, IndexError):
            return
    else:
        item_name = next((s.item for s in _REPLIED if match.key in s.used and match.key != "use_item_effects"), None)
    if item_name is None:
        return
    to = message.get("Recipent") or {}
    here = registry.characters(town_id=town_id)
    char = next((c for c in here if c.char_id == _id(to.get("CharacterId"))), None)
    if char is None:
        account = [c for c in here if (to.get("Platform") or "").lower() == TWITCH and c.twitch_id == to.get("PlatformId")]
        char = account[0] if len(account) == 1 else None
    item = next((i for i in char.items if i.name == item_name), None) if char is not None else None
    if item is not None:
        registry.track_item_use(char.char_id, item.item_id, count)


def _by_id(players: Iterable[dict] | None) -> dict[str, dict] | None:
    return None if players is None else {_id(row.get("id")): row for row in players}
