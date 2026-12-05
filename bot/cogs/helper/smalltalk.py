"""Small talk from ravenhelper-bot's ``main.py``: `hello`/`hi`, `goodbye`/`bye`,
and the owner-only `rf_reauth`.

Only on the `?` prefix, as the helper's commands were. Its own `uptime` and
`pong` are dropped: this bot already answers `uptime` and `ping` on both
prefixes.
"""

from __future__ import annotations

import logging

from utils.helper_utils import is_bot_owner

from ...commands.cog import Cog
from ...commands.decorators import checks, command
from ...commands.enums import Prefixes
from ...commands.events import CommandEvent
from ...commands.exceptions import CommandError

logger = logging.getLogger(__name__)


class SmallTalkCog(Cog):
    """The helper's greetings, and a way for the owner to re-authenticate the
    RavenNest API client."""

    default_dispatchers = Prefixes.HELPER

    @command(name="hello", aliases=["hi"])
    async def hello(self, ctx: CommandEvent, username: str = ""):
        """Say hi.

        Args:
            username: Name to greet (defaults to you).
        """
        if not username:
            username = ctx.message.author_login
        await ctx.message.send(f"hiii {username}!")

    @command(name="goodbye", aliases=["bye"])
    async def goodbye(self, ctx: CommandEvent, username: str = ""):
        """Say bye.

        Args:
            username: Name to say bye to (defaults to you).
        """
        if not username:
            username = ctx.message.author_login
        await ctx.message.send(f"byeee {username}")

    @command(name="rf_reauth", aliases=["rfreauth"])
    @checks(is_bot_owner())
    async def rf_reauth(self, ctx: CommandEvent):
        """Re-authenticate the RavenNest API client. Owner only."""
        ravennest = self.g_ctx.ravennest
        if ravennest is None:
            raise CommandError("The RavenNest client isn't set up.")
        try:
            authenticated = await ravennest._authenticate()
        except Exception as e:
            logger.error("RavenNest re-authentication failed", exc_info=True)
            raise CommandError(f"Re-authentication failed: {e}")
        await ctx.message.send("Successful" if authenticated else "Unsuccessful")
