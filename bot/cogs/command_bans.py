"""`!cmdban`, `!cmdunban` and `!cmdbans`: keep a user from some or all of the bot's commands.

The list and its rules are in `bot/commands/bans.py`. `!control ban` and `!aiban` write
to the same list.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from itertools import groupby
from typing import Optional

from bot.commands.bans import ALL_COMMANDS, CommandBan, FoundUser, find_user, utcnow
from bot.commands.checks import MinPermissionLevel
from bot.commands.cog import Cog
from bot.commands.decorators import checks, command, parameter
from bot.commands.enums import UserRole
from bot.commands.events import CommandEvent
from bot.commands.exceptions import CommandError
from bot.config import TWITCH
from bot.identity import chat_platform
from bot.lootlog import parse_duration
from utils.format_time import TimeSize, format_seconds
from utils.utils import upload_to_bin

logger = logging.getLogger(__name__)

# The longest list `!cmdbans` writes in chat; longer ones are a paste.
INLINE_CHARS = 400
ALL_WORDS = ("all", "everything", "*")


def parse_end(text: str) -> datetime:
    """When a ban for `text` ("7d", "2 weeks") ends, as naive UTC."""
    try:
        duration = parse_duration(text)
        if duration is not None:
            return utcnow() + duration
    except OverflowError:
        pass
    raise CommandError(f"'{text}' is not a duration, try 12h, 7d or 2w")


def time_left(ban: CommandBan) -> str:
    seconds = max(1, (ban.expires_at - utcnow()).total_seconds())
    return format_seconds(seconds, TimeSize.MEDIUM_SPACES, 2, include_zero=False)


class CommandBansCog(Cog):
    help_doc = """
    Keep a user from some or all of the bot's commands, in every town.

    - A ban covers the command's aliases and subcommands, on both prefixes: one from `stock` covers `!stock all`.
    - A name is one on the platform of the chat you say it in, or on the other when nobody there has it. `kick:someone` and `twitch:someone` say which.
    - Bans follow the account, not the name, also when a Kick user links their Twitch login on Ravenfall. They end by themselves with `--for=7d`.
    - The game's own commands (`!raid`, `!train`, ...) and channel point rewards aren't covered.

    **Examples**

    ```text
    !cmdban someone exchange
    !cmdban someone stock all, loot --for=7d --reason="spamming"
    !cmdban someone all
    !cmdunban someone loot
    !cmdbans someone
    ```
    """

    async def _find(self, ctx: CommandEvent, user: str) -> FoundUser:
        return await find_user(self.global_context, user, prefer=chat_platform(ctx.message))

    def _resolve(self, text: str) -> list[str]:
        """The commands named in `text` (separated by commas), by their own names.

        A name that is different commands on `!` and `?` stands for both.
        """
        prefixes = tuple(self.event_manager.command_prefixes())
        targets: list[str] = []
        unknown: list[str] = []
        for part in text.split(","):
            name = " ".join(part.lower().split())
            for prefix in prefixes:
                name = name.removeprefix(prefix)
            if not name:
                continue
            if name in ALL_WORDS:
                return [ALL_COMMANDS]
            found = [
                d.listeners_and_aliases[name].name.lower()
                for d in self.event_manager.command_dispatchers() if name in d.listeners_and_aliases
            ]
            if not found:
                unknown.append(name)
            targets += [t for t in found if t not in targets]
        if unknown:
            raise CommandError(f"The bot has no command called {', '.join(repr(n) for n in unknown)}")
        if not targets:
            raise CommandError("Name the commands, separated by commas, or say all")
        return targets

    def _label(self, target: str) -> str:
        """`!exchange`, or `?items` for a command only the other prefix has."""
        if target == ALL_COMMANDS:
            return "every command"
        for d in self.event_manager.command_dispatchers():
            if target in d.listeners:
                return f"{d.prefix}{target}"
        return f"!{target}"

    def _labels(self, targets: list[str]) -> str:
        return ", ".join(self._label(t) for t in targets)

    @command(name="cmdban", aliases=["commandban"])
    @parameter("commands", greedy=True)
    @parameter("for_", display_name="for")
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def cmdban(
        self, ctx: CommandEvent, user: str, commands: str, *,
        for_: Optional[str] = None, reason: Optional[str] = None,
    ):
        """Ban a user from some or all of the bot's commands, in every town.

        Args:
            user: Username to ban, or kick:name or twitch:name.
            commands: The commands, separated by commas, or all.
            for_: How long the ban lasts, e.g. 12h, 7d or 2w. Without it, until lifted.
            reason: A note for the ban list.
        """
        targets = self._resolve(commands)
        expires_at = parse_end(for_) if for_ else None
        found = await self._find(ctx, user)
        bans = self.global_context.command_bans
        await bans.ban(
            found.login, found.user_id, targets, added_by=ctx.message.author_login, reason=reason,
            expires_at=expires_at, platform=found.platform,
        )
        text = f"{found.name} can no longer use {self._labels(targets)}"
        if expires_at is not None:
            text += f" until {expires_at:%d %B %Y %H:%M} UTC"
        if found.user_id is None and found.platform != TWITCH:
            text += ". I haven't seen that account yet, so the ban goes by name only"
        elif found.user_id is None:
            text += ". Twitch didn't find that account, so the ban goes by name only"
        await ctx.message.reply(f"{text}.")

    @command(name="cmdunban", aliases=["commandunban"])
    @parameter("commands", greedy=True)
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def cmdunban(self, ctx: CommandEvent, user: str, commands: Optional[str] = None):
        """Lift a user's command bans.

        Args:
            user: Username to unban, or kick:name or twitch:name.
            commands: The commands, separated by commas. Without them, every ban is lifted.
        """
        targets = self._resolve(commands) if commands else [ALL_COMMANDS]
        everything = targets == [ALL_COMMANDS]
        found = await self._find(ctx, user)
        login = found.name
        bans = self.global_context.command_bans
        lifted = await bans.unban(
            found.login, found.user_id, None if everything else targets, by=ctx.message.author_login,
            platform=found.platform,
        )
        if everything:
            if lifted:
                await ctx.message.reply(f"{login} can use {self._labels([b.target for b in lifted])} again.")
            else:
                await ctx.message.reply(f"{login} has no command bans.")
            return

        parts = []
        # Still banned by a wider ban: everything, or the command this is a subcommand of
        left = bans.of_user(found.login, found.user_id, found.platform)
        still = {t: next((b for b in left if b.covers(t)), None) for t in targets}
        lifted_targets = {b.target for b in lifted}
        if free := [t for t in targets if still[t] is None and t in lifted_targets]:
            parts.append(f"{login} can use {self._labels(free)} again.")
        if never := [t for t in targets if still[t] is None and t not in lifted_targets]:
            parts.append(f"{login} was not banned from {self._labels(never)}.")
        for target, ban in still.items():
            if ban is not None:
                parts.append(
                    f"{login} still can't use {self._label(target)}: the ban is from {self._label(ban.target)}."
                )
        await ctx.message.reply(" ".join(parts))

    @command(name="cmdbans", aliases=["commandbans", "cmdbanlist"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def cmdbans(self, ctx: CommandEvent, user: Optional[str] = None):
        """List who is banned from which commands.

        Args:
            user: Show only this user's bans, with who added them and why.
        """
        bans = self.global_context.command_bans
        if user:
            who = await self._find(ctx, user)
            found = bans.of_user(who.login, who.user_id, who.platform)
            if not found:
                await ctx.message.reply(f"{who.name} has no command bans.")
                return
            await ctx.message.reply(f"{who.name} is banned from {'; '.join(self._details(b) for b in found)}")
            return

        active = bans.active()
        if not active:
            await ctx.message.reply("No one is banned from any command.")
            return
        users = [(login, list(group)) for login, group in groupby(sorted(active, key=lambda b: b.name), key=lambda b: b.name)]
        inline = "; ".join(f"{login}: {self._labels([b.target for b in group])}" for login, group in users)
        if len(inline) <= INLINE_CHARS:
            await ctx.message.reply(f"Command bans: {inline}")
            return
        lines = [f"Command bans ({len(users)} users, {datetime.now(UTC):%d %B %Y %H:%M UTC}):"]
        for login, group in users:
            lines += ["", login, *(f"  {self._details(b)}" for b in group)]
        try:
            url = await upload_to_bin("\n".join(lines))
        except Exception:
            logger.exception("Couldn't upload the command ban list")
            url = None
        names = ", ".join(login for login, _ in users[:10])
        more = f" and {len(users) - 10} more" if len(users) > 10 else ""
        await ctx.message.reply(f"Command bans ({len(users)} users): {names}{more}" + (f" ✦ {url}" if url else ""))

    def _details(self, ban: CommandBan) -> str:
        """`!exchange (2 days left, by mod1: spamming)`."""
        notes = []
        if ban.expires_at is not None:
            notes.append(f"{time_left(ban)} left")
        if ban.added_by:
            notes.append(f"by {ban.added_by}")
        text = ", ".join(notes)
        if ban.reason:
            text += f": {ban.reason}" if text else ban.reason
        return self._label(ban.target) + (f" ({text})" if text else "")
