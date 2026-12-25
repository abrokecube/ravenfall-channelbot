"""`!towerrushstop` and `!towerrestart`: chat votes that end the tower's boss rush or
restart the tower (bot/towervote.py).

They also answer to the game's own words (`!tower rush stop`, `!tower close`, and
the others the game takes), and RavenBot's `tower_command` for those never reaches
the game (`RFChannel.tower_vote_command`). The streamer and moderators skip the vote.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Mapping, Optional

from .. import eventinfo
from ..chatplayer import NotPlaying, by_character, game_player
from ..commands.cog import Cog
from ..commands.decorators import command, on_message, parameter
from ..commands.enums import UserRole
from ..commands.events import CommandEvent, KickMessageEvent, MessageEvent, TwitchMessageEvent
from ..identity import chat_platform
from ..ravenfall import is_away
from ..towervote import (
    FAIL_COOLDOWN_SECONDS, VOTE_ACTIONS, VOTE_SECONDS, TowerVote, TowerVoteKind, TowerVotes, parse_ballot,
)
from utils import utils

logger = logging.getLogger(__name__)

# How long after closing the tower the bot sends the starter's `!tower`, so the
# floors have emptied before it opens again.
REOPEN_DELAY_SECONDS = 5


def in_tower(row: Mapping[str, Any]) -> bool:
    """Whether a `players` row is in the tower (on a floor or in its town)."""
    if 'intower' in row:
        return bool(row.get('intower'))
    return is_away(row) and not row.get('indungeon')


class TowerVoteCog(Cog):
    help_doc = f"""
    Chat votes for the tower. `!towerrushstop` (or the game's `!tower rush stop`) ends the boss rush, and
    `!towerrestart` (or the game's `!tower close`) closes the tower and opens it again for whoever asked.

    - Anyone can start a vote; it counts as their yes. Type `yes` or `no` in chat within {VOTE_SECONDS} seconds.
    - More yes than no carries it out. A loss or a tie keeps that command from starting again for
      {FAIL_COOLDOWN_SECONDS} seconds.
    - The streamer and moderators skip the vote.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.towns: dict[str, TowerVotes] = {}
        self._tasks: set[asyncio.Task] = set()

    async def stop(self):
        for task in list(self._tasks):
            task.cancel()

    def _town(self, room_name: str):
        manager = getattr(self.global_context, "ravenfall_manager", None)
        return manager.get_channel(channel_name=room_name) if manager is not None else None

    def _votes(self, channel) -> TowerVotes:
        return self.towns.setdefault(str(channel.channel_id), TowerVotes())

    @command(name=TowerVoteKind.RUSH_STOP.value, aliases=eventinfo.tower_rush_stop_aliases())
    @parameter("text", raw=True)
    async def towerrushstop(self, ctx: CommandEvent, text: Optional[str] = None):
        """Start a chat vote to end the tower's boss rush. Mods end it at once.

        Args:
            text: Ignored.
        """
        await self._start(ctx, TowerVoteKind.RUSH_STOP)

    @command(name=TowerVoteKind.RESTART.value, aliases=eventinfo.tower_close_aliases())
    @parameter("text", raw=True)
    async def towerrestart(self, ctx: CommandEvent, text: Optional[str] = None):
        """Start a chat vote to close the tower and open it again with you in it. Mods restart it at once.

        Args:
            text: Ignored.
        """
        await self._start(ctx, TowerVoteKind.RESTART)

    async def _refusal(self, channel, kind: TowerVoteKind) -> str | None:
        """Why the command can't run now, or None."""
        if channel.is_restarting():
            return "Ravenfall is restarting."
        if kind == TowerVoteKind.RUSH_STOP:
            if not channel.tower_rush_running():
                return "No boss rush is on."
            return None
        players = await channel.get_players()
        if players is None:
            return "Ravenfall is offline. Try again later."
        if not any(in_tower(p) for p in players):
            return "Nobody is in the tower."
        return None

    async def _start(self, ctx: CommandEvent, kind: TowerVoteKind):
        msg = ctx.message
        if not isinstance(msg, (TwitchMessageEvent, KickMessageEvent)):
            return
        if str(msg.author_id) == str(msg.bot_user_id):
            return  # the freeze watch's own !tower rush stop goes to the game
        channel = self._town(msg.room_name)
        if channel is None:
            return
        votes = self._votes(channel)
        now = time.monotonic()
        is_mod = any(role.level() >= UserRole.MODERATOR.level() for role in msg.author_roles)
        vote = votes.vote
        if vote is not None and not is_mod:
            if vote.kind == kind:
                # A second !towerrushstop while its vote is open is a yes
                vote.cast(str(msg.author_id), True)
                yes, no = vote.tally()
                await msg.reply(f"Your yes is counted ({yes} yes, {no} no, {vote.seconds_left(now)} s left).")
            else:
                await msg.reply(
                    f"A vote to {VOTE_ACTIONS[vote.kind]} is on. Wait {vote.seconds_left(now)} s for it to end."
                )
            return
        refusal = await self._refusal(channel, kind)
        if refusal:
            await msg.reply(refusal)
            return

        if is_mod:
            if vote is not None and vote.kind == kind:
                votes.vote = None  # decided: its timer finds it gone and says nothing
            logger.info(f"{channel.channel_name}: {msg.author_login} used !{kind.value} as a moderator")
            await self._carry_out(
                channel, kind, msg.author_login, msg.id, user_id=str(msg.author_id), platform=chat_platform(msg),
            )
            return

        left = votes.cooldown_left(kind, now)
        if left > 0:
            await msg.reply(
                f"The last vote to {VOTE_ACTIONS[kind]} didn't pass. Try again in {utils.pl(round(left) or 1, 'second')}."
            )
            return

        vote = votes.open(kind, str(msg.author_id), msg.author_login, msg.id, now, chat_platform(msg))
        logger.info(f"{channel.channel_name}: {msg.author_login} started a vote to {VOTE_ACTIONS[kind]}")
        await msg.send(
            f"@{msg.author_login} wants to {VOTE_ACTIONS[kind]}. Type yes or no in chat within {VOTE_SECONDS} seconds!"
        )
        task = asyncio.create_task(self._finish(channel, votes, vote, msg))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @on_message(lambda e: parse_ballot(e.text) is not None)
    async def ballot(self, ctx: MessageEvent, result: Any):
        if not isinstance(ctx, (TwitchMessageEvent, KickMessageEvent)) or str(ctx.author_id) == str(ctx.bot_user_id):
            return
        channel = self._town(ctx.room_name)
        if channel is None:
            return
        votes = self.towns.get(str(channel.channel_id))
        if votes is None or votes.vote is None:
            return
        if self.global_context.command_bans.is_banned(
            ctx.author_login, ctx.author_id, votes.vote.kind.value, platform=chat_platform(ctx),
        ):
            return
        votes.vote.cast(str(ctx.author_id), parse_ballot(ctx.text))

    async def _finish(self, channel, votes: TowerVotes, vote: TowerVote, msg: MessageEvent):
        await asyncio.sleep(max(0.0, vote.ends_at - time.monotonic()))
        if votes.vote is not vote:
            return
        votes.close(time.monotonic())
        yes, no = vote.tally()
        what = VOTE_ACTIONS[vote.kind]
        logger.info(f"{channel.channel_name}: the vote to {what} ended {yes} yes, {no} no")
        if not vote.passed():
            await msg.send(
                f"The vote to {what} didn't pass ({yes} yes, {no} no). "
                f"!{vote.kind.value} can be used again in {FAIL_COOLDOWN_SECONDS} seconds."
            )
            return
        refusal = await self._refusal(channel, vote.kind)
        if refusal:
            await msg.send(f"The vote to {what} passed ({yes} yes, {no} no), but: {refusal}")
            return
        await msg.send(f"The vote to {what} passed ({yes} yes, {no} no).")
        await self._carry_out(
            channel, vote.kind, vote.starter_login, vote.message_id,
            user_id=vote.starter_id, platform=vote.starter_platform,
        )

    async def _carry_out(
        self, channel, kind: TowerVoteKind, login: str, message_id: str, *, user_id: str, platform: str,
    ):
        if kind == TowerVoteKind.RUSH_STOP:
            # The game announces the end to everyone
            await channel.force_tower_command("rush stop", correlation_id=message_id)
            return
        # The game replies that the tower closed; the starter's !tower opens it again
        await channel.force_tower_command("close", correlation_id=message_id)
        await asyncio.sleep(REOPEN_DELAY_SECONDS)
        if by_character(channel, platform):
            await self._reopen_as_player(channel, login, message_id, user_id, platform)
            return
        players = await channel.get_players()
        name = login.casefold()
        if players is not None and not any(str(p.get('name', '')).casefold() == name for p in players):
            await channel.send_chat_message(
                f"The tower is closed. {channel.ravenbot_prefixes[0]}tower opens it again.",
                reply_id=message_id, ignore_error=True,
            )
            return
        await channel.send_tower_as(login, "", correlation_id=message_id)
        logger.info(f"{channel.channel_name}: restarted the tower, opened again by {login}")

    @staticmethod
    async def _reopen_as_player(channel, login: str, message_id: str, user_id: str, platform: str):
        """Open the closed tower for the starter's own player, who may have another name than in chat."""
        try:
            player = await game_player(channel, user_id, login, platform)
        except NotPlaying:
            await channel.send_chat_message(
                f"The tower is closed. {channel.ravenbot_prefixes[0]}tower opens it again.",
                reply_id=message_id, ignore_error=True,
            )
            return
        await channel.send_tower_as(player.name, "", correlation_id=message_id, sender=player.sender)
        logger.info(f"{channel.channel_name}: restarted the tower, opened again by {player.name}")
