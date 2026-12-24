"""Keeps the helper registry up to date: characters from RavenNest, towns from the games.

- **Characters**: every account in turn, two at a time and three characters each, then a
  short rest and again, as ravenfall-multichat does.
- **Towns**: once a minute each town's `players` rows are searched for the characters'
  ids. The rows are the ones the rest of the bot asked for if they're recent enough.
- **Desync**: how much later a character levels up by its exp per hour than by the time
  the game reported. Games that fall behind RavenNest show it on all their players.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

import ravenpy

from .registry import HelperAccount, HelperCharacter, HelperItem, HelperRegistry

if TYPE_CHECKING:
    from bot.ravenfallmanager import RFChannelManager

logger = logging.getLogger(__name__)

CHARACTERS_PER_ACCOUNT = 3
ACCOUNTS_AT_ONCE = 2
ROUND_PAUSE_S = 5.0
READ_TIMEOUT_S = 45.0
# This many pairs of accounts failing in a row means RavenNest is down: stop the round and wait
FAILED_GROUPS_LIMIT = 3
OUTAGE_PAUSE_S = 60.0
# Requests that never ended before no more are sent (see `read_account`)
UNANSWERED_LIMIT = 60

PLACE_INTERVAL_S = 60.0
PLAYERS_MAX_AGE_S = 120.0  # `players` costs the game rows squared, so an older answer will do

# The game sends expPerHour as a whole number, so recomputing the level-up time from it is off by up to
# (time to level up) / expPerHour seconds. Training "all" reports Health, whose level up is often months or
# years away, which makes that error hundreds to thousands of seconds: such characters say nothing about desync.
MAX_DESYNC_ERROR_S = 2.0
MAX_SKILL_LEVEL = 999
# A town's desync only counts characters read this close to the newest one, and is
# unknown once that is this old
DESYNC_SAMPLE_WINDOW_S = 120.0
DESYNC_MAX_AGE_S = 300.0


# Desync

def desync_error_s(training_time_server: timedelta, exp_per_hour: float) -> float:
    """The most the desync of a character can be off by, from expPerHour being rounded to a whole number."""
    if exp_per_hour <= 0:
        return math.inf
    return abs(training_time_server.total_seconds()) / exp_per_hour


def character_desync_s(char: ravenpy.Character) -> float | None:
    """How many seconds behind the character's game is, or None when the character can't tell."""
    if not char.training_stats or char.exp_per_hour <= 0:
        return None
    stat = char.training_stats[0]
    if stat.level >= MAX_SKILL_LEVEL:
        return None
    by_server = char.estimated_level_time - char.time_recieved
    if desync_error_s(by_server, char.exp_per_hour) > MAX_DESYNC_ERROR_S:
        return None
    by_exp = (stat.total_exp_for_level - stat.level_exp) / (char.exp_per_hour / 3600)
    return by_exp - by_server.total_seconds()


def trimmed_mean(samples: Iterable[float]) -> float:
    """The mean without the highest and lowest fifth."""
    samples = sorted(samples)
    trim = round(len(samples) * 0.2)
    if trim:
        samples = samples[trim:-trim]
    return sum(samples) / len(samples)


def town_desyncs(characters: Iterable[HelperCharacter], now: float) -> dict[str, float]:
    """Each town's desync in seconds, by channel id. Towns without a recent sample are left out."""
    samples = [c for c in characters if c.desync_s is not None and c.read_at is not None]
    if not samples:
        return {}
    newest = max(c.read_at for c in samples)
    if now - newest > DESYNC_MAX_AGE_S:
        return {}
    towns: dict[str, list[float]] = {}
    for char in samples:
        if char.town_id is not None and newest - char.read_at <= DESYNC_SAMPLE_WINDOW_S:
            towns.setdefault(char.town_id, []).append(char.desync_s)
    return {town: trimmed_mean(values) for town, values in towns.items()}


# Reading RavenNest

@dataclass
class AccountRead:
    """What RavenNest said about an account's characters."""

    characters: list[HelperCharacter] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # one per character slot that couldn't be read


# Requests past their time limit that haven't ended
_unanswered: set[asyncio.Future] = set()


def logged_in(rfapi: ravenpy.RavenNest) -> bool:
    """Whether the client can ask anything. Without a login it answers every request with nothing."""
    return bool(getattr(rfapi, "_auth", None))


def to_helper_character(char: ravenpy.Character) -> HelperCharacter:
    return HelperCharacter(
        char_id=char.char_id.lower(),
        twitch_id=str(char.twitch_id),
        login=char.user_name.lower(),
        index=char.index,
        read_at=char.time_recieved.timestamp(),
        name=char.name,
        training=char.training.name if char.training else None,
        items=tuple(
            HelperItem(
                item_id=item.item.id, name=item.item.name, amount=item.amount, soulbound=item.soulbound,
                enchantments=tuple((e.stat.name, round(e.percentage * 100, 4)) for e in item.enchantments),
            )
            for item in char.items if item.amount > 0
        ),
        coins=char.coins,
        desync_s=character_desync_s(char),
    )


def _request_ended(request: asyncio.Future) -> None:
    _unanswered.discard(request)
    if not request.cancelled():
        request.exception()  # keeps a late failure from being logged as never looked at


async def read_account(
    rfapi: ravenpy.RavenNest, twitch_id: str, *, timeout: float = READ_TIMEOUT_S,
) -> AccountRead:
    """Read an account's characters. Failures are in the result's `errors`, never raised.

    A request that takes too long is left running: cancelling one that is logging in
    again would leave the shared client waiting for that login for good.
    """
    if not logged_in(rfapi):
        return AccountRead(errors=["not logged in to RavenNest"])
    if len(_unanswered) >= UNANSWERED_LIMIT:
        return AccountRead(errors=[f"{len(_unanswered)} earlier RavenNest requests never ended, restart the bot"])
    requests = [
        asyncio.ensure_future(rfapi.get_character(twitch_id, str(number + 1)))
        for number in range(CHARACTERS_PER_ACCOUNT)
    ]
    for request in requests:
        request.add_done_callback(_request_ended)
    await asyncio.wait(requests, timeout=timeout)
    result = AccountRead()
    seen = set()
    for request in requests:
        if not request.done():
            _unanswered.add(request)
            result.errors.append("RavenNest took too long to answer")
            continue
        try:
            char = request.result()
            char = to_helper_character(char) if char is not None else None
        except Exception as e:
            result.errors.append(f"{type(e).__name__}: {e.__cause__ or e}")
            continue
        # For a number it doesn't have, RavenNest looks for a character of that name instead
        if char is None or char.char_id in seen:
            continue
        if char.twitch_id != twitch_id:
            result.errors.append(f"RavenNest sent a character of account {char.twitch_id}")
            continue
        seen.add(char.char_id)
        result.characters.append(char)
    return result


class HelperRefresher:
    """Runs the reads for as long as the bot does. Call `start` from the main loop."""

    def __init__(self, manager: RFChannelManager, registry: HelperRegistry):
        self.manager = manager
        self.registry = registry
        self._task: asyncio.Task[None] | None = None
        self._login: asyncio.Task[None] | None = None
        self._failing: set[str] = set()  # accounts whose last read failed, by id

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="helper-registry")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        while not self.registry.loaded:
            try:
                await self.registry.load()
            except Exception:
                logger.exception("Couldn't load the helper accounts, trying again in a minute")
                await asyncio.sleep(60)
        async with asyncio.TaskGroup() as group:
            group.create_task(self._refresh_forever())
            group.create_task(self._place_forever())

    async def _refresh_forever(self) -> None:
        while True:
            pause = OUTAGE_PAUSE_S
            try:
                if await self.refresh_round():
                    pause = ROUND_PAUSE_S
            except Exception:
                logger.exception("Refreshing the helper accounts failed")
            await asyncio.sleep(pause)

    async def _place_forever(self) -> None:
        while True:
            try:
                await self.place_characters()
            except Exception:
                logger.exception("Finding the helpers' towns failed")
            await asyncio.sleep(PLACE_INTERVAL_S)

    # RavenNest

    async def refresh_round(self) -> bool:
        """Read every account once. False if RavenNest isn't answering."""
        if not self.manager.ravennest_is_online:
            return False
        if not logged_in(self.manager.rfapi):
            self._log_in()
            return False
        accounts = self.registry.accounts()
        failed_groups = 0
        for start in range(0, len(accounts), ACCOUNTS_AT_ONCE):
            group = accounts[start:start + ACCOUNTS_AT_ONCE]
            answered = await asyncio.gather(*(self.refresh_account(account) for account in group))
            failed_groups = 0 if any(answered) else failed_groups + 1
            if failed_groups >= FAILED_GROUPS_LIMIT:
                logger.warning("RavenNest isn't answering, keeping what is known about the helper accounts")
                return False
        self.registry.finish_round()
        await self.registry.save()
        return True

    async def refresh_account(self, account: HelperAccount) -> bool:
        """Read one account. False if nothing at all could be read."""
        mark = self.registry.mark()
        read = await read_account(self.manager.rfapi, account.twitch_id)
        self.registry.apply_read(account.twitch_id, read.characters, mark=mark, complete=not read.errors)
        failing = bool(read.errors or not read.characters)
        if failing != (account.twitch_id in self._failing):
            if failing:
                self._failing.add(account.twitch_id)
                reason = "; ".join(dict.fromkeys(read.errors)) or "RavenNest has no characters for it"
                logger.warning(f"Couldn't fully read helper account {account.login}: {reason}")
            else:
                self._failing.discard(account.twitch_id)
                logger.info(f"Helper account {account.login} can be read again")
        return bool(read.characters) or not read.errors

    def _log_in(self) -> None:
        """Log in to RavenNest again if the login at startup didn't work. One attempt at a time."""
        if self._login is None or self._login.done():
            logger.warning("Not logged in to RavenNest, logging in again")
            self._login = asyncio.create_task(self.manager.rfapi.login(), name="helper-ravennest-login")
            self._login.add_done_callback(_request_ended)

    # The games

    async def place_characters(self) -> None:
        """Find out which town each character is in."""
        channels = list(self.manager.channels)
        answers = await asyncio.gather(
            *(c.get_players(max_age=PLAYERS_MAX_AGE_S, suppress_timeout_error=True) for c in channels),
            return_exceptions=True,
        )
        towns: dict[str, set[str] | None] = {}
        for channel, players in zip(channels, answers):
            if isinstance(players, BaseException):
                logger.warning(f"Couldn't read who is in {channel.channel_name}", exc_info=players)
                players = None
            towns[channel.channel_id] = (
                None if players is None
                else {str(p["id"]).lower() for p in players if isinstance(p, dict) and p.get("id")}
            )
        self.registry.place(towns)
        await self.registry.save()
