"""Simple redeem utilities and helpers.

Small utilities for creating channel point rewards.
"""

from typing import Optional, Dict, Any
from ..commands.cog import Cog
from ..commands.decorators import command, checks
from ..commands.enums import UserRole
from ..commands.events import CommandEvent, TwitchMessageEvent
from ..commands.checks import TwitchOnly, MinPermissionLevel
# from ..commands import Context, Commands, TwitchRedeemContext, TwitchContext, checks, parameter
# from ..command_enums import UserRole, Platform
# from ..command_utils import HasRole, TwitchOnly
# from ..commands_old.cog import Cog

class RedeemCog(Cog):
    """Cog exposing simple reward management commands for Twitch channels."""
    @command(name="createreward")
    @checks(TwitchOnly, MinPermissionLevel(UserRole.MODERATOR))
    async def createreward(self, ctx: CommandEvent, title: str = "New reward", cost: int = 1000, prompt: str = None):
        """Create a custom Twitch channel point reward.

        Args:
            title: Title of the channel point reward.
            cost: Cost of the reward in channel points.
            prompt: Optional description shown to viewers when redeeming.
        """
        m: TwitchMessageEvent = ctx.message
        if m.channel_twitch is None:
            await ctx.message.reply("This channel has no Twitch login for its channel points.")
            return
        await m.channel_twitch.create_custom_reward(
            ctx.message.room_id,
            title,
            cost = cost,
            prompt = prompt
        )
        await ctx.message.reply("Created reward")
    
