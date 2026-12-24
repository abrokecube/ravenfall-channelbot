"""The helpers' commands (`!rs`, `?sailall`, `?say`, ...), for chat and for the bot's private server.

The cogs (bot/cogs/game.py, bot/cogs/helpers.py) and `POST /helpers/command` (bot/server.py) run
the same functions, so both check the same things first. `run_command` takes the `?` texts, in
towns whose `helper_commands` is "bot". In the other towns ravenfall-multichat has them, and only
the checks of the scroll commands are used.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from bot.commands.exceptions import CommandError
from bot.config import BOT
from bot.gamecommands.parsers import SAILABLE_ISLANDS
from bot.message_builders import RavenBotMessageBuilder
from bot.models import RFChannelEvent
from utils.format_time import TimeSize, format_seconds
from utils.utils import pl, pl2

from .actions import EXP_SCROLL, SCROLLS, ActionResult, ScrollKind, ScrollOutcome, ScrollResult
from .registry import StockUnknown
from .source import ScrollCounts

if TYPE_CHECKING:
    from bot.commands.events import CommandEvent
    from bot.ravenfallchannel import RFChannel

logger = logging.getLogger(__name__)

RESTART_SOON_S = 60
MAX_EXP_MULTIPLIER = 100
MAX_EXP_SCROLLS = MAX_EXP_MULTIPLIER - 1
SAIL_REPLY_TIMEOUT = 5  # the game only answers when a player can't be sent

SAY_AS_RE = re.compile(r"-(?:as|a|user|u)[:=](\S+)\s+", re.IGNORECASE)
PLAYER_RE = re.compile(r"[\w-]{1,30}", re.ASCII)


async def answer(ctx: CommandEvent, result: ActionResult) -> None:
    """Say in chat what came of a command, unless chat has it already.

    Raises:
        CommandError: It didn't work.
    """
    if result.shown or (result.ok and not result.message):
        return
    if not result.ok:
        raise CommandError(result.message or "That didn't work.")
    await ctx.message.reply(result.message)


# Scrolls

async def scroll_counts(channel: RFChannel) -> ScrollCounts:
    """The shared scrolls, in the town and in all of them."""
    try:
        return await channel.manager.helper_source.scroll_counts(channel.channel_id)
    except StockUnknown as e:
        logger.warning(f"Couldn't get the scroll stock of {channel.channel_name}: {e}")
        raise CommandError("Could not get the scroll stock. Try again later.")


async def scroll_stock(channel: RFChannel, name: str) -> int:
    """How many of a scroll there are in the town. An error if that isn't known."""
    counts = await scroll_counts(channel)
    try:
        return counts.in_town(name)
    except StockUnknown:
        raise CommandError("The scrolls haven't all been counted yet. Try again in a few minutes.")


async def scrolls_text(channel: RFChannel) -> str:
    scrolls = await scroll_counts(channel)
    counts = {
        "Raid Scroll": scrolls.town,
        "Dungeon Scroll": scrolls.town,
        "Exp Multiplier Scroll": scrolls.total,
        "Ferry Scroll": scrolls.town,
        "Tower Boss Scroll": scrolls.town,
    }
    scroll_list = [f"{pl(where[name], name)}" for name, where in counts.items()]
    uncounted = " (not all of them are counted yet)" if scrolls.total_unread else ""
    return f"Available channel scrolls: {', '.join(scroll_list)}{uncounted}"


def _check_restart(channel: RFChannel) -> None:
    if channel.is_restarting():
        raise CommandError("Ravenfall is restarting")
    if channel.get_seconds_until_restart() <= RESTART_SOON_S:
        raise CommandError("Ravenfall will restart soon")


async def check_scroll(channel: RFChannel, kind: ScrollKind) -> None:
    """Refuse a raid, dungeon, ferry or tower scroll that can't be used now.

    Raises:
        CommandError: Why not.
    """
    ferry = None
    if kind in (ScrollKind.RAID, ScrollKind.DUNGEON):
        queue_len = channel.get_scroll_queue_length()
        if queue_len > 0:
            raise CommandError(
                f"There {pl2(queue_len, 'is', 'are', False)} currently {pl(queue_len, 'scrolls')} in the queue. "
                f"Wait until the queue is empty."
            )
    elif kind is ScrollKind.FERRY:
        ferry = await channel.get_query("select * from ferry")
        if not ferry:
            raise CommandError("Ravenfall is offline. Try again later.")

    name = SCROLLS[kind].item
    if await scroll_stock(channel, name) == 0:
        raise CommandError(f"Currently out of {name.lower()}s.")

    if ferry is not None:
        if ferry['boost']['isactive']:
            left = format_seconds(ferry['boost']['remainingtime'], size=TimeSize.LONG, include_zero=False)
            raise CommandError(f"There is currently an active ferry boost, ending in {left}.")
        return
    _check_restart(channel)
    if kind is not ScrollKind.TOWER:
        if channel.event == RFChannelEvent.DUNGEON:
            raise CommandError("There is currently an active dungeon")
        if channel.event == RFChannelEvent.RAID:
            raise CommandError("There is currently an active raid")


async def _exp_stock(channel: RFChannel, wanted: int) -> tuple[int, str]:
    """The exp scrolls a command in this town can use, and why there may be more, or ""."""
    if channel.helper_commands == BOT:
        return await channel.manager.helper_actions.exp_stock(wanted)
    counts = await scroll_counts(channel)
    count = counts.total[EXP_SCROLL]
    # multichat leaves the towns of the bot alone
    for town in channel.manager.channels:
        if town.helper_commands == BOT:
            count -= (await scroll_counts(town)).town[EXP_SCROLL]
    return count, "The scrolls haven't all been counted yet." if counts.total_unread else ""


async def check_exp_scrolls(channel: RFChannel, count: int, ravennest: Any = None) -> int:
    """How many exp scrolls bring the multiplier to its maximum.

    Args:
        count: The most to use.
        ravennest: The RavenNest client, by default the manager's.

    Raises:
        CommandError: They can't or shouldn't be used now.
    """
    m_client, m_server = await asyncio.gather(
        channel.get_query("select * from multiplier", fresh=True),
        (ravennest or channel.manager.rfapi).get_global_mult(),
        return_exceptions=True,
    )
    if isinstance(m_client, Exception) or not m_client:
        raise CommandError("Ravenfall is offline. Try again later.")
    if isinstance(m_server, Exception):
        raise CommandError("RavenNest is offline. Try again later.")

    scrolls_remaining, uncounted = await _exp_stock(channel, min(count, MAX_EXP_MULTIPLIER))
    if scrolls_remaining <= 0:
        raise CommandError(uncounted or "Currently out of exp multiplier scrolls.")

    s_duration = s_remaining = c_duration = c_remaining = 0
    if m_server.multiplier > 1:
        s_duration = (m_server.end_time - m_server.start_time).total_seconds()
        s_remaining = (m_server.end_time - datetime.now(tz=UTC)).total_seconds()
    if m_client["multiplier"] > 1:
        c_duration = m_client["duration"]
        c_remaining = m_client["timeleft"]
    if c_duration >= s_duration:
        duration, remaining, multiplier = c_duration, c_remaining, m_client["multiplier"]
    else:
        duration, remaining, multiplier = s_duration, s_remaining, m_server.multiplier

    if multiplier == MAX_EXP_MULTIPLIER:
        raise CommandError("Multiplier is already maxed.")
    needed = MAX_EXP_MULTIPLIER - multiplier
    if needed > count:
        raise CommandError(
            f"The number of scrolls used must result in a 100x multiplier. ({needed} scrolls are needed)"
        )
    if needed > scrolls_remaining:
        raise CommandError(
            f"There are not enough scrolls in stock to reach 100x multiplier. "
            f"(stock: {scrolls_remaining}, required: {needed}){f' {uncounted}' if uncounted else ''}"
        )
    if multiplier > 1 and remaining / duration < 0.8:
        raise CommandError("Wait for the current multiplier to expire before using this command again.")
    return needed


async def use_scrolls(channel: RFChannel, kind: ScrollKind, count: int = 1) -> ActionResult:
    """Have the bot's helpers use what `check_scroll` or `check_exp_scrolls` found fine."""
    actions = channel.manager.helper_actions
    result: ScrollResult = await (
        actions.use_exp_scrolls(channel, count) if kind is ScrollKind.EXP else actions.use_scroll(channel, kind)
    )
    return ActionResult(result.outcome is ScrollOutcome.USED, result.message, result.shown)


# Towns whose helpers the bot commands

async def _scroll(channel: RFChannel, kind: ScrollKind) -> ActionResult:
    await check_scroll(channel, kind)
    return await use_scrolls(channel, kind)


async def _exp_scrolls(channel: RFChannel, args: str) -> ActionResult:
    if args and not args.isdecimal():
        raise CommandError("Usage: ?exps [number]")
    needed = await check_exp_scrolls(channel, int(args) if args else MAX_EXP_SCROLLS)
    return await use_scrolls(channel, ScrollKind.EXP, int(needed))


async def _scrolls(channel: RFChannel) -> ActionResult:
    return ActionResult(True, await scrolls_text(channel))


async def _town_desync(channel: RFChannel) -> ActionResult:
    source = channel.manager.helper_source
    desync = (await source.town_desyncs()).get(channel.channel_id)
    if desync is None:
        return ActionResult(False, "The town's desync isn't known right now.")
    read = ""
    if source.desync_read_at is not None:
        ago = format_seconds(max(1, time.time() - source.desync_read_at), TimeSize.SMALL_SPACES)
        read = f" Updated {ago} ago."
    return ActionResult(True, f"Estimated town desync: {desync:.1f} s.{read}")


async def _say(channel: RFChannel, args: str) -> ActionResult:
    login = None
    if match := SAY_AS_RE.match(args):
        login, args = match[1], args[match.end():]
    if not args:
        raise CommandError("Usage: ?say [-as:<login>] <command>")
    return await channel.manager.helper_actions.say(channel, args, login)


async def _sail(channel: RFChannel, args: str) -> ActionResult:
    """Send any player of the town to an island, as the streamer, whose player the game lets do that.

    The game says nothing when the player goes, and also when it leaves one alone that is
    already there or can't leave, so those are looked up first.
    """
    words = args.split()
    if len(words) != 2:
        raise CommandError("Usage: ?sail <player> <island>")
    player, island = words[0].lstrip("@").lower(), words[1].lower()
    if island not in SAILABLE_ISLANDS:
        raise CommandError(f"The ferry doesn't sail to '{words[1]}'.")
    if not PLAYER_RE.fullmatch(player):
        raise CommandError(f"'{words[0]}' is not a player's name.")
    if channel.is_restarting():
        raise CommandError("Ravenfall is restarting")
    players = await channel.get_players()
    if players is None:
        raise CommandError("The game isn't answering right now.")
    row = next((p for p in players if str(p.get("name")).lower() == player), None)
    if row is None:
        raise CommandError(f"{player} is not in {channel.channel_name}.")
    if (row.get("island") or "").lower() == island:
        return ActionResult(True, f"{player} is already on {island.capitalize()}.")
    if any(row.get(column) for column in ("indungeon", "intower", "induel", "away")):
        raise CommandError(f"{player} can't leave right now.")

    # The island first: the game takes the first word for an island if one starts with it
    message = RavenBotMessageBuilder(await channel.streamer_sender(), "ferry_travel", f"{island} {player}").build()
    response = await channel.link.send_to_game_and_wait(message, timeout=SAIL_REPLY_TIMEOUT)
    if not response.get("success"):
        raise CommandError("Could not talk to the game.")
    if response.get("timeout") or not response.get("responses"):
        return ActionResult(True, f"Sent {player} to {island.capitalize()}.")
    reply = response["responses"][0]
    match = channel.rfloc.identify_string(reply["Format"])
    if match is not None and match.key == "not_playing":
        raise CommandError("The streamer's own character has to be in the game to send others.")
    raise CommandError(channel.rfloc.translate_string(reply["Format"], reply["Args"], match).strip())


def _plain(run: Callable[[RFChannel], Awaitable[ActionResult]]) -> Callable[[RFChannel, str], Awaitable[ActionResult]]:
    """A command that takes no arguments."""
    async def command(channel: RFChannel, args: str) -> ActionResult:
        if args:
            raise CommandError(f"This command takes nothing after it, not '{args}'.")
        return await run(channel)

    return command


_relog = _plain(lambda channel: channel.manager.helper_actions.relog_random(channel))
_desync = _plain(_town_desync)
COMMANDS: dict[str, Callable[[RFChannel, str], Awaitable[ActionResult]]] = {
    "sailall": _plain(lambda channel: channel.manager.helper_actions.sail_all(channel)),
    "raidall": _plain(lambda channel: channel.manager.helper_actions.raid_all(channel)),
    "joinall": _plain(lambda channel: channel.manager.helper_actions.join_all(channel)),
    "resync": _relog, "relog": _relog, "randrelog": _relog,
    "towndesync": _desync, "desync": _desync,
    "say": _say,
    "sail": _sail,
    "rs": _plain(lambda channel: _scroll(channel, ScrollKind.RAID)),
    "ds": _plain(lambda channel: _scroll(channel, ScrollKind.DUNGEON)),
    "fs": _plain(lambda channel: _scroll(channel, ScrollKind.FERRY)),
    "ts": _plain(lambda channel: _scroll(channel, ScrollKind.TOWER)),
    "exps": _exp_scrolls,
    "scrolls": _plain(_scrolls),
}


async def run_command(channel: RFChannel, text: str) -> ActionResult:
    """Run a `?` command, like `?sailall`, in a town whose helpers the bot commands."""
    text = text.strip()
    if len(text.splitlines()) != 1:
        return ActionResult(False, "Send one command, on one line.")
    if channel.helper_commands != BOT:
        return ActionResult(False, f"{channel.channel_name} still uses multichat for its helpers. Nothing was done.")
    name, _, args = text.partition(" ")
    command = COMMANDS.get(name[1:].lower()) if name.startswith("?") else None
    if command is None:
        return ActionResult(False, f"'{name[:30]}' isn't one of the helpers' commands: ?{', ?'.join(COMMANDS)}.")
    try:
        return await command(channel, args.strip())
    except CommandError as e:
        return ActionResult(False, e.message)
