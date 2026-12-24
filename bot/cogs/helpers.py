"""`!helper add`, `!helper remove` and `!helper list`: the owner's helper accounts.

Only added with `HELPER_REGISTRY_ENABLED` on. The accounts are kept in `bot/helpers/registry.py`.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime

from bot.commands.bans import lookup_twitch_id
from bot.commands.checks import MinPermissionLevel
from bot.commands.cog import Cog
from bot.commands.decorators import checks, command
from bot.commands.enums import UserRole
from bot.commands.events import CommandEvent
from bot.commands.exceptions import CommandError
from bot.helpers.compare import Comparison
from bot.helpers.refresh import read_account, town_desyncs
from bot.helpers.registry import NEVER_RANDOM_LOGINS, HelperAccount, HelperCharacter, HelperRegistry
from database.session import get_async_session
from database.utils import seen_user_id
from utils.format_time import format_seconds
from utils.markdown import md_escape, md_table
from utils.utils import upload_to_bin

logger = logging.getLogger(__name__)

TWITCH_LOGIN_RE = re.compile(r"^[a-z0-9_]{1,25}$")


def describe(char: HelperCharacter) -> str:
    """`2 (Main, Fishing)`."""
    name = f"{char.name}, " if char.name != str(char.index) else ""
    return f"{char.index} ({name}{char.training or 'not training'})"


class HelpersCog(Cog):
    help_doc = """
    The streamer's helper accounts: which there are and which town each of their characters is in.

    **Examples**

    ```text
    !helper list
    !helper add someaccount
    !helper add 123456789
    !helper remove someaccount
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
        await ctx.message.reply(
            f"Added {login} (id {twitch_id}). Characters: {characters}. Once !control uses this list, "
            "anyone who can use !control will be able to control them."
        )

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
