"""`!loot`: the loot log, answered by the bot instead of the game.

The game keeps `!loot` only in memory, for raid and dungeon drops, until the
player leaves or the game restarts. The bot drops RavenBot's `get_loot` before
the game sees it (`RFChannel.process_ravenbot_message`) and answers from 30 days
of loot it saw announced in chat (`bot/lootlog.py`), in the game's format.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Optional

from utils import utils
from utils.routines import routine

from .. import lootlog
from ..chatplayer import NotPlaying, game_player
from ..commands.cog import Cog
from ..commands.decorators import command, cooldown, parameter
from ..commands.enums import BucketType
from ..commands.events import CommandEvent, KickMessageEvent, MessageEvent, TwitchMessageEvent
from ..config import KICK
from ..identity import current_user_id, is_kick_only

logger = logging.getLogger(__name__)


class LootCog(Cog):
    help_doc = """
    `!loot` lists what you've looted in the last 2 days (newest first), keeping up to 30 days of history
    across restarts. Only includes loot announced in chat: raid, break, dungeon, gate, tower, hero wave, pirates
    and chest drops, treasure, items found while training, pet eggs, quest rewards, and tokens.

    - **Filter:** `!loot raid`, `!loot last dungeon`, `!loot tower`, `!loot egg`, `!loot sword`,
      `!loot raid or dungeon`, `!loot sword and raid`.
    - **Window:** `!loot 5d`, `!loot --time=12h` (or `-t 12h`), `!loot all` (30 days).
    - **Someone else:** `!loot --player=name` (or `-p name`).
    - On Kick your own loot is found by your player in this town, so join it first.
    - Long lists show the latest 3 items with a paste link for the rest. `!loot clear` does nothing.
    """

    async def setup(self):
        self.purge.start()

    async def stop(self):
        self.purge.cancel()

    @routine(delta=timedelta(hours=1), wait_remainder=True, max_attempts=None)
    async def purge(self):
        await lootlog.purge_old_loot()

    def _towns(self) -> dict[str, str]:
        manager = getattr(self.global_context, "ravenfall_manager", None)
        return {str(c.channel_id): c.channel_name for c in getattr(manager, "channels", None) or []}

    @command(name="loot")
    @parameter("text", raw=True)
    @cooldown(1, 5, BucketType.USER)
    async def loot(self, ctx: CommandEvent, text: Optional[str] = None):
        """Show your loot from the last 2 days (up to 30), newest first.

        Args:
            text: A filter (`raid`, `last dungeon`, `tower`, an item name, `... and ...`, `... or ...`), a window (`5d`, `--time=12h`, `-t all`), and `--player=name` / `-p name` for someone else's loot.
        """
        msg = ctx.message
        if not isinstance(msg, (TwitchMessageEvent, KickMessageEvent)):
            return
        manager = getattr(self.global_context, "ravenfall_manager", None)
        town = manager.get_channel(channel_name=msg.room_name) if manager is not None else None
        if town is None:
            return  # towns only: there is no game to have loot from elsewhere
        wanted = lootlog.parse_command(text)
        user = None
        if isinstance(msg, KickMessageEvent) and wanted.player is None and wanted.query.text.strip().lower() != "clear":
            user = await self._kick_user(msg, town)
        reply = await lootlog.answer(
            wanted,
            asker=msg.author_login,
            towns=self._towns(),
            upload=utils.upload_to_bin,
            here=str(town.channel_id),
            user=user,
        )
        if reply:
            await msg.reply(reply)

    @staticmethod
    async def _kick_user(msg: MessageEvent, town) -> lootlog.LootUser:
        """Whose loot a Kick chatter's `!loot` means. Not that of the player with their Kick name.

        Raises:
            NotPlaying: They aren't in the town, and have no Twitch login whose loot there could be.
        """
        user_id = current_user_id(msg.author_id)
        try:
            player = await game_player(town, user_id, msg.author_login, KICK)
        except NotPlaying:
            if is_kick_only(user_id):
                raise
            return lootlog.LootUser(user_id)
        return lootlog.LootUser(user_id, player.name, str(town.channel_id))
