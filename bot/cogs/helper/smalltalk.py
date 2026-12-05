"""Small talk from ravenhelper-bot's ``main.py``: `hello`/`hi`, `goodbye`/`bye`,
and the owner-only `rf_reauth`.

Only on the `?` prefix, as the helper's commands were. Its own `uptime` and
`pong` are dropped: this bot already answers `uptime` and `ping` on both
prefixes.
"""

from __future__ import annotations

import logging

from utils.helper_utils import is_bot_owner

from ...commands.checks import FunctionCheck
from ...commands.cog import Cog
from ...commands.decorators import checks, command
from ...commands.enums import Prefixes
from ...commands.events import CommandEvent
from ...commands.exceptions import CommandError

logger = logging.getLogger(__name__)

# Owner-only, hidden from the help listing for everyone else.
_OWNER_ONLY = FunctionCheck(is_bot_owner())
_OWNER_ONLY.hide_in_help = True


class SmallTalkCog(Cog):
    """The helper's greetings, and a way for the owner to re-authenticate the
    RavenNest API client."""

    default_dispatchers = Prefixes.HELPER

    help_doc = """
    Simple chat greetings on the `?` prefix (`?hello` / `?hi` and `?goodbye` / `?bye`).
    """

    @command(name="hello", aliases=["hi"])
    async def hello(self, ctx: CommandEvent, username: str = ""):
        """Greet yourself or another user in chat.

        Args:
            username: Name to greet (defaults to you).
        """
        if not username:
            username = ctx.message.author_login
        await ctx.message.send(f"hiii {username}!")

    @command(name="goodbye", aliases=["bye"])
    async def goodbye(self, ctx: CommandEvent, username: str = ""):
        """Say goodbye to yourself or another user in chat.

        Args:
            username: Name to say goodbye to (defaults to you).
        """
        if not username:
            username = ctx.message.author_login
        await ctx.message.send(f"byeee {username}")

    @command(name="rf_reauth", aliases=["rfreauth"])
    @checks(_OWNER_ONLY)
    async def rf_reauth(self, ctx: CommandEvent):
        """Re-authenticate the RavenNest API client."""
        ravennest = self.g_ctx.ravennest
        if ravennest is None:
            raise CommandError("The RavenNest client isn't set up.")
        try:
            authenticated = await ravennest._authenticate()
        except Exception as e:
            logger.error("RavenNest re-authentication failed", exc_info=True)
            raise CommandError(f"Re-authentication failed: {e}")
        await ctx.message.send("Successful" if authenticated else "Unsuccessful")
