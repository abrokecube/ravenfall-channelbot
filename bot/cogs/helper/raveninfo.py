"""RavenNest service answers carried over from ravenhelper-bot's
``components/raveninfo.py``: the global exp multiplier and an API latency test.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from ...commands.cog import Cog
from ...commands.checks import FunctionCheck
from ...commands.decorators import checks, command
from ...commands.enums import Prefixes
from ...commands.events import CommandEvent
from utils.helper_utils import TimeSize, format_timedelta, is_bot_owner

# Owner-only, hidden from the help listing for everyone else.
_OWNER_ONLY = FunctionCheck(is_bot_owner())
_OWNER_ONLY.hide_in_help = True


class HelperRavenInfoCog(Cog):
    """Global exp multiplier and a RavenNest response-time test."""

    default_dispatchers = Prefixes.HELPER

    help_doc = """
    Global RavenNest status queries on the `?` prefix.

    - Use `?multiplier` (or `?mult`) to check the global EXP multiplier directly from RavenNest (works even when a town is offline).
    """

    @command(name="multiplier", aliases=["mult"])
    async def multiplier(self, ctx: CommandEvent):
        """Show the current global EXP multiplier and time remaining from RavenNest."""
        mult = await self.g_ctx.ravennest.get_global_mult()
        now = datetime.now(timezone.utc)
        time_left = mult.end_time - now
        if now > mult.end_time:
            out_text = "Current global exp multiplier is 1×."
        else:
            out_text = (
                f"Current global exp multiplier is {mult.multiplier}×, "
                f"ending in {format_timedelta(time_left, TimeSize.LONG)}, "
                f"thanks to {mult.event_name}!"
            )
        await ctx.message.send(out_text, me=True)

    @command(name="ravenresponsetime", aliases=["ravenping"])
    @checks(_OWNER_ONLY)
    async def ravenresponsetime(self, ctx: CommandEvent):
        """Measure RavenNest API latency with a short burst of requests.

        Sends up to 10 requests over 4 seconds and reports min, max, and
        average response times.
        """
        await ctx.message.send("Testing for 4 seconds...")
        response_times = []
        master_t1 = time.monotonic()
        for _ in range(10):
            t1 = time.monotonic()
            await self.g_ctx.ravennest._exp_multiplier()
            t2 = time.monotonic()
            response_times.append(t2 - t1)
            if t2 - master_t1 > 4:
                break
        t_min = int(min(response_times) * 1000)
        t_max = int(max(response_times) * 1000)
        t_avg = int((sum(response_times) / len(response_times)) * 1000)
        await ctx.message.send(
            f"Sent {len(response_times)} requests to RavenNest. "
            f"Min = {t_min}ms, Max = {t_max}ms, Avg = {t_avg}ms",
            me=True,
        )
