"""The owner's helpers: `!helper` for the accounts, and `?sailall` and the like for what they do.

Only added with `HELPER_REGISTRY_ENABLED` on. The accounts are kept in `bot/helpers/registry.py`.
The `?` commands are for towns whose `helper_commands` is "bot". In the others ravenfall-multichat
answers them, so the bot stays silent there.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from bot.commands.bans import lookup_twitch_id
from bot.commands.checks import MinPermissionLevel
from bot.commands.cog import Cog
from bot.commands.converters import RFChannelConverter
from bot.commands.decorators import checks, command, cooldown, parameter
from bot.commands.enums import BucketType, Prefixes, UserRole
from bot.commands.events import CommandEvent, MessageEvent
from bot.commands.exceptions import CommandError
from bot.config import BOT, REGISTRY, get_settings
from bot.helpers.commands import answer, run_command
from bot.helpers.compare import Comparison
from bot.helpers.refresh import read_account, town_desyncs
from bot.helpers.registry import NEVER_RANDOM_LOGINS, HelperAccount, HelperCharacter, HelperRegistry
from bot.ravenfallchannel import RFChannel
from database.session import get_async_session
from database.utils import seen_user_id
from utils.format_time import format_seconds
from utils.markdown import md_escape, md_table
from utils.utils import upload_to_bin

if TYPE_CHECKING:
    from bot.commands.global_context import GlobalContext

logger = logging.getLogger(__name__)

TWITCH_LOGIN_RE = re.compile(r"^[a-z0-9_]{1,25}$")


def describe(char: HelperCharacter) -> str:
    """`2 (Main, Fishing)`."""
    name = f"{char.name}, " if char.name != str(char.index) else ""
    return f"{char.index} ({name}{char.training or 'not training'})"


def town_of(g_ctx: GlobalContext, message: MessageEvent) -> RFChannel | None:
    """The town whose chat a message is in."""
    manager = g_ctx.ravenfall_manager
    return manager.get_channel(channel_name=message.room_name) if manager is not None else None


def in_bot_town(g_ctx: GlobalContext, message: MessageEvent) -> bool:
    town = town_of(g_ctx, message)
    return town is not None and town.helper_commands == BOT


class HelpersCog(Cog):
    help_doc = """
    The streamer's helper accounts: which there are, which town each of their characters is in,
    and what they do there. The `?` commands act on the helpers in the town they're used in.

    **Examples**

    ```text
    !helper list
    !helper add someaccount
    !helper add 123456789
    !helper remove someaccount
    !helper join someaccount 2 -c=town1
    !helper leave someaccount
    ?sailall
    ?say !multiplier
    ?say -as:someaccount !sail heim
    ```
    """

    @property
    def manager(self):
        return self.global_context.ravenfall_manager

    def _registry(self) -> HelperRegistry:
        registry = self.manager.helpers if self.manager is not None else None
        if registry is None or not registry.loaded:
            raise CommandError("The helper accounts aren't loaded yet")
        return registry

    async def _find_id(self, account: str) -> tuple[str, bool]:
        """The Twitch id for a login or id, and whether the bot's own records are all there is to go by."""
        if account.isdecimal():
            return account, False
        if not TWITCH_LOGIN_RE.match(account):
            raise CommandError(f"'{account}' is not a Twitch username or id")
        twitch_id = await lookup_twitch_id(self.global_context, account)
        if twitch_id is not None:
            return twitch_id, False
        async with get_async_session() as session:
            twitch_id = await seen_user_id(session, account)
        if twitch_id is None:
            raise CommandError(f"Couldn't find {account} on Twitch. Use the account's Twitch id instead")
        return twitch_id, True

    @command(name="helper add")
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def helper_add(self, ctx: CommandEvent, account: str):
        """Add one of the streamer's accounts to the helper accounts.

        Args:
            account: The account's Twitch username, or its id, which always works.
        """
        registry = self._registry()
        account = account.lstrip("@").lower()
        known = registry.account(account)
        if known is None:
            twitch_id, from_records = await self._find_id(account)
            known = registry.account(twitch_id)
        if known is not None:
            await ctx.message.reply(f"{known.login} is already a helper account.")
            return

        mark = registry.mark()
        read = await read_account(self.global_context.ravennest, twitch_id)
        if read.errors:
            logger.warning(f"Couldn't read {account} (id {twitch_id}) to add it: {'; '.join(read.errors)}")
            raise CommandError("RavenNest didn't answer properly, try again in a minute")
        if not read.characters:
            raise CommandError(f"{account} has no Ravenfall characters, so it wasn't added")
        login = read.characters[0].login
        if from_records and login != account:
            # The name may have gone to someone else since the bot saw it
            raise CommandError(
                f"The account the bot knows as {account} is called {login} now. If that's the one, add {twitch_id}"
            )
        await registry.add_account(
            HelperAccount(twitch_id, login, never_random=login in NEVER_RANDOM_LOGINS), read.characters,
            mark=mark, added_by=ctx.message.author_login,
        )
        characters = ", ".join(describe(c) for c in read.characters)
        in_use = get_settings().helper_reads == REGISTRY
        await ctx.message.reply(f"Added {login} (id {twitch_id}). Characters: {characters}. " + (
            "Anyone who can use !control can control them now." if in_use else
            "Once !control uses this list, anyone who can use !control will be able to control them."
        ))

    @command(name="helper remove", aliases=["helper delete"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def helper_remove(self, ctx: CommandEvent, account: str):
        """Remove a helper account. Its characters stay in the game.

        Args:
            account: The account's username or Twitch id.
        """
        registry = self._registry()
        account = account.lstrip("@").lower()
        known = registry.account(account)
        if known is None:
            raise CommandError(f"{account} is not a helper account")
        await registry.remove_account(known.twitch_id, by=ctx.message.author_login)
        await ctx.message.reply(f"{known.login} is no longer a helper account.")

    @command(name="helper list", aliases=["helper"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def helper_list(self, ctx: CommandEvent):
        """List the helper accounts' characters with their town, training and desync."""
        registry = self._registry()
        accounts = registry.accounts()
        if not accounts:
            await ctx.message.reply("There are no helper accounts. Add one with !helper add.")
            return
        characters = registry.characters()
        towns = {c.channel_id: c.channel_name for c in self.manager.channels}
        comparison = self.manager.helper_comparison
        paste = build_list(accounts, characters, towns, comparison.last if comparison else None, time.time())
        try:
            url = await upload_to_bin(paste, markdown=True, title="Helper accounts")
        except Exception:
            logger.exception("Couldn't upload the helper account list")
            url = None
        count = f"{len(accounts)} helper accounts, {len(characters)} characters"
        await ctx.message.reply(f"{count} ✦ {url}" if url else f"{count}. Couldn't upload the list.")

    def _characters(self, account: str) -> list[HelperCharacter]:
        account = account.lstrip("@").lower()
        known = self._registry().account(account)
        if known is None:
            raise CommandError(f"{account} is not a helper account")
        return [c for c in self._registry().characters() if c.twitch_id == known.twitch_id]

    @command(name="helper join")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def helper_join(self, ctx: CommandEvent, account: str, number: int = None, *, channel: RFChannel = 'this'):
        """Put a helper in a town whose helpers the bot commands.

        Args:
            account: The account's username or Twitch id.
            number: Which of its characters (defaults to the one last in this town, or else 1).
            channel: Target channel (defaults to the current channel).
        """
        if channel.helper_commands != BOT:
            raise CommandError(f"{channel.channel_name} still uses multichat for its helpers")
        characters = self._characters(account)
        if number is None:
            number = next((c.index for c in characters if c.town_id == channel.channel_id), 1)
        char = next((c for c in characters if c.index == number), None)
        if char is None:
            raise CommandError(f"{account} has no character {number}")
        await answer(ctx, await self.manager.helper_actions.join(char, channel))

    @command(name="helper leave")
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def helper_leave(self, ctx: CommandEvent, account: str, number: int = None):
        """Take a helper out of its town until `!helper join` or `?joinall`.

        Args:
            account: The account's username or Twitch id.
            number: Which of its characters (defaults to the one in this town, or else its only one in a town).
        """
        towns = {c.channel_id: c for c in self.manager.channels}
        characters = [c for c in self._characters(account) if number in (None, c.index) and c.town_id in towns]
        here = town_of(self.global_context, ctx.message)
        if len(characters) > 1 and here is not None:
            characters = [c for c in characters if c.town_id == here.channel_id] or characters
        if not characters:
            raise CommandError(f"{account}{f' ({number})' if number else ''} isn't in one of the bot's towns")
        if len(characters) > 1:
            raise CommandError(
                "Which one? " + ", ".join(f"{c.index} is in {towns[c.town_id].channel_name}" for c in characters)
            )
        if towns[characters[0].town_id].helper_commands != BOT:
            raise CommandError(f"{towns[characters[0].town_id].channel_name} still uses multichat for its helpers")
        await answer(ctx, await self.manager.helper_actions.leave(characters[0]))

    async def _run(self, ctx: CommandEvent, text: str) -> None:
        await answer(ctx, await run_command(town_of(self.global_context, ctx.message), text))

    @command(name="say", prefixes=Prefixes.HELPER, available=in_bot_town)
    @parameter("text", raw=True)
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def say(self, ctx: CommandEvent, text: str):
        """Have a helper in this town give a game command, like `?say !multiplier`.

        Any helper does it, or the one named first, like `?say -as:someaccount !sail heim`. Only
        the game commands `!control` allows work.

        Args:
            text: The game command, after `-as:<login>` if a certain helper has to give it.
        """
        await self._run(ctx, f"?say {text}")

    @command(name="sailall", prefixes=Prefixes.HELPER, available=in_bot_town)
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def sailall(self, ctx: CommandEvent):
        """Have every helper in this town sail."""
        await self._run(ctx, "?sailall")

    @command(name="raidall", prefixes=Prefixes.HELPER, available=in_bot_town)
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def raidall(self, ctx: CommandEvent):
        """Turn on auto raid for every helper in this town."""
        await self._run(ctx, "?raidall")

    @command(name="joinall", prefixes=Prefixes.HELPER, available=in_bot_town)
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def joinall(self, ctx: CommandEvent):
        """Put this town's helpers that aren't in the game back in."""
        await self._run(ctx, "?joinall")

    @command(name="resync", aliases=["relog", "randrelog"], prefixes=Prefixes.HELPER, available=in_bot_town)
    @cooldown(1, 60, BucketType.CHANNEL)
    async def resync(self, ctx: CommandEvent):
        """Have a random helper leave and rejoin, which can fix a town that is out of sync."""
        await self._run(ctx, "?resync")

    # `?desync` is a character's (bot/cogs/helper/characters.py)
    @command(name="towndesync", prefixes=Prefixes.HELPER, available=in_bot_town)
    async def towndesync(self, ctx: CommandEvent):
        """Show how far this town is out of sync with RavenNest."""
        await self._run(ctx, "?towndesync")


def build_list(
    accounts: list[HelperAccount],
    characters: list[HelperCharacter],
    towns: dict[str, str],
    comparison: Comparison | None,
    now: float,
) -> str:
    """The `!helper list` paste, in Markdown."""
    def town_name(town_id: str | None) -> str:
        return towns.get(town_id, town_id) if town_id else "unknown"

    in_game = {True: "yes", False: "no", None: "?"}
    rows = []
    for char in characters:
        read = char.read_at is not None
        rows.append((
            md_escape(char.login),
            char.index,
            md_escape(char.name) if read else "",
            md_escape(town_name(char.town_id)),
            in_game[char.in_game],
            (char.training or "nothing") if read else "",
            f"{char.desync_s:.1f} s" if read and char.desync_s is not None else "",
            f"{format_seconds(max(0, now - char.read_at))} ago" if read else "not yet",
        ))
    lines = [
        "# Helper accounts",
        "",
        f"{len(accounts)} accounts, {len(characters)} characters, {datetime.now(UTC):%d %B %Y %H:%M UTC}",
        "",
        md_table(
            ["Account", "#", "Character", "Town", "In game", "Training", "Desync", "Read"], rows, align="lrllllrr",
        ),
    ]
    with_characters = {c.twitch_id for c in characters}
    if empty := [a for a in accounts if a.twitch_id not in with_characters]:
        lines += ["", "No characters read yet: " + ", ".join(md_escape(a.login) for a in empty)]
    if desyncs := town_desyncs(characters, now):
        lines += ["", "## Desync", ""]
        lines += [f"- {md_escape(town_name(t))}: {s:.1f} s" for t, s in sorted(desyncs.items())]
    lines += ["", "## Compared with multichat", ""]
    if comparison is None:
        lines.append("Not compared yet.")
    else:
        lines.append(
            f"{comparison.characters} characters compared {format_seconds(max(0, now - comparison.at))} ago, "
            f"{len(comparison.differences)} differences."
        )
        lines += ["", *(f"- {md_escape(d)}" for d in comparison.differences)]
    return "\n".join(lines)
