"""AI help cog: `!ask` plus its moderator commands.

`!ask` never blocks the command dispatcher: it checks bans, switches and rate limits,
then answers in a background task on the same loop. The on/off switches and bans are
saved in the database like `!control`'s (`bot/cogs/control.py`). With nothing saved
`!ask` is on, because `AI_HELP_ENABLED` is already the opt-in.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from typing import Optional

from twitchAPI.helper import first

from bot.ai_help.service import AiHelpService
from bot.ai_help.types import AskContext
from bot.commands.checks import MinPermissionLevel
from bot.commands.cog import Cog
from bot.commands.converters import RFChannelConverter
from bot.commands.decorators import checks, command, on_message, parameter
from bot.commands.enums import UserRole
from bot.commands.events import CommandEvent, MessageEvent
from bot.config import get_settings
from bot.ravenfallchannel import RFChannel
from database.session import get_async_session
from database.utils import (
    AI_HELP_SWITCH_GLOBAL,
    ban_ai_help_user,
    clear_town_ai_help_switches,
    load_ai_help_banned_users,
    load_ai_help_switches,
    save_ai_help_switch,
    unban_ai_help_user,
)
from utils.utils import upload_to_bin

logger = logging.getLogger(__name__)

TWITCH_LOGIN_RE = re.compile(r"^[a-z0-9_]{1,25}$")
MAX_QUESTION_CHARS = 400
BANLIST_INLINE_CHARS = 350


def _highest_role(roles: set[UserRole]) -> UserRole:
    return max(roles or {UserRole.USER}, key=lambda r: r.level())


class AiHelpCog(Cog):
    """`!ask` and the commands that manage it."""

    help_doc = """
    Ask the bot questions about itself, Ravenfall, or the stream: `!ask <question>`.

    **What You Can Ask**

    - **Knowledge base & live data:** Answers draw from a maintained Markdown knowledge base as well as live town and character data — active boosts, events, stream quests, player stats, character profiles, and item info/prices.
    - **Automatic deep code lookups:** If a game or bot mechanic isn't in the knowledge base yet (or the note is flagged outdated after a patch), the bot searches the game, RavenNest, and RavenBot source code in the background, saves a new note, and pings you in chat when it's ready. You can also ask for a deeper check directly in your question (e.g. *"check the code for..."*).
    - **Long answers:** When an answer is too long for chat (such as a list or table), the bot uploads it to a paste and replies with the link.

    **Limits & Moderation**

    - **Rate limits:** Up to 3 questions per minute per user and 5 per minute per channel. Deep code lookups also have a per-user cooldown and a shared hourly/daily budget.
    - **Moderator controls:** Turn `!ask` on or off per town or globally (`!aion`, `!aioff`, `!aion global`, `!aioff global`), manage user bans (`!aiban`, `!aiunban`, `!aibanlist`), force a source sync (`!aisync`), or inspect status and budgets (`!aistatus`).

    **Examples**

    ```text
    !ask how does dungeon loot work?
    !ask what's my woodcutting level and what boost is active in this town?
    !ask check the game code for the exact sailing exp formula
    ```
    """

    def __init__(self, event_manager, *, service: AiHelpService | None = None):
        super().__init__(event_manager)
        self.service = service or AiHelpService(get_settings(), self.global_context)
        self._global_enabled = True
        self._town_enabled: dict[str, bool] = {}
        self._banned: dict[str, str | None] = {}
        self._loaded = False
        self._tasks: set[asyncio.Task] = set()
        self._rate_notified: dict[str, float] = {}

    async def setup(self):
        await self.service.start()

    async def stop(self):
        await self.service.stop()

    # Switches and bans

    async def _ensure_loaded(self) -> None:
        """Loads the saved switches and bans once. On a database error, retries next time."""
        if self._loaded:
            return
        try:
            async with get_async_session() as session:
                saved = await load_ai_help_switches(session)
                banned = await load_ai_help_banned_users(session)
        except Exception:
            logger.error("Failed to load !ask switches", exc_info=True)
            return
        self._global_enabled = saved.pop(AI_HELP_SWITCH_GLOBAL, True)
        self._town_enabled = saved
        self._banned = banned
        self._loaded = True

    def is_enabled(self, channel_id: str | int) -> bool:
        """Whether `!ask` is on in `channel_id`."""
        return self._town_enabled.get(str(channel_id), self._global_enabled)

    def is_banned(self, login: str, user_id: str | int | None) -> bool:
        """Whether this user is banned from `!ask`, by id or by login."""
        if login and login.lower() in self._banned:
            return True
        return user_id is not None and str(user_id) in {i for i in self._banned.values() if i}

    async def _set_switch(self, ctx: CommandEvent, channel: RFChannel | None, enabled: bool) -> None:
        await self._ensure_loaded()
        word = "on" if enabled else "off"
        async with get_async_session() as session:
            if channel is None:
                await clear_town_ai_help_switches(session)
                await save_ai_help_switch(session, AI_HELP_SWITCH_GLOBAL, enabled)
            else:
                await save_ai_help_switch(session, channel.channel_id, enabled)
        if channel is None:
            self._global_enabled = enabled
            self._town_enabled.clear()
            logger.info(f"!ask turned {word} globally by {ctx.message.author_login}")
            await ctx.message.reply(f"!ask is now {word} everywhere.")
        else:
            self._town_enabled[str(channel.channel_id)] = enabled
            logger.info(f"!ask turned {word} for {channel.channel_name} by {ctx.message.author_login}")
            await ctx.message.reply(f"!ask is now {word} in {channel.channel_name}.")

    async def _lookup_twitch_id(self, login: str) -> str | None:
        try:
            twitch = self.global_context.bot_twitch or self.global_context.ravenfall_manager.chat.twitch
            user = await first(twitch.get_users(logins=[login]))
        except Exception:
            logger.warning(f"Could not look up the Twitch id of {login}", exc_info=True)
            return None
        return str(user.id) if user is not None else None

    # Chat history

    @on_message(lambda e: True)
    async def record_chat(self, ctx: MessageEvent, _result: bool):
        """Feeds each chat message to the short-term history `!ask` uses for follow-ups."""
        service = self.service
        if not service.settings.ai_help_enabled or not service.history.enabled:
            return
        try:
            __ = service.record_chat_message(
                str(ctx.room_id), ctx.author_login, str(ctx.author_id) if ctx.author_id else None,
                ctx.text or "", ctx.id, bot_user_id=str(ctx.bot_user_id) if ctx.bot_user_id else None,
            )
        except Exception:
            logger.warning("Couldn't record a chat line for !ask", exc_info=True)

    # !ask

    def _context(self, ctx: CommandEvent) -> AskContext:
        msg = ctx.message
        manager = self.global_context.ravenfall_manager
        managed = manager is not None and manager.get_channel(channel_id=msg.room_id) is not None
        return AskContext(
            caller_username=msg.author_login,
            caller_user_id=str(msg.author_id),
            caller_role=_highest_role(msg.author_roles).value,
            channel_name=msg.room_name,
            channel_id=str(msg.room_id),
            is_managed_town=managed,
            message_id=msg.id,
        )

    async def _answer(self, ctx: CommandEvent, ask_ctx: AskContext, question: str) -> None:
        try:
            outcome = await self.service.ask(ask_ctx, question)
            for i, part in enumerate(outcome.messages()):
                if i == 0:
                    await ctx.message.reply(part)
                else:
                    await ctx.message.send(part)
        except Exception:
            logger.error("!ask background task failed", exc_info=True)

    async def wait_idle(self) -> None:
        """Waits for running `!ask` answers (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    @command(name="ask")
    @parameter("question", greedy=True)
    async def ask(self, ctx: CommandEvent, question: Optional[str] = None):
        """Ask the AI helper about the bot, Ravenfall, or the stream.

        Uses the knowledge base and live town/character data for fast answers.
        For missing or outdated game mechanics (or when you ask it to check the
        code), it queues a background source lookup and pings you with the result.

        Args:
            question: Your question in plain language (no quotes needed).
        """
        if not self.service.settings.ai_help_enabled:
            await ctx.message.reply("AI help isn't turned on for this bot.")
            return
        question = " ".join((question or "").split())
        if not question:
            await ctx.message.reply("Ask a question, e.g. !ask how does dungeon loot work?")
            return
        await self._ensure_loaded()
        msg = ctx.message
        if self.is_banned(msg.author_login, msg.author_id):
            await msg.reply("You can't use !ask.")
            return
        if not self.is_enabled(msg.room_id):
            await msg.reply("!ask is turned off here.")
            return
        if not self.service.configured:
            await msg.reply("AI help isn't set up yet.")
            return
        ask_ctx = self._context(ctx)
        limited = self.service.check_rate_limits(ask_ctx)
        if limited is not None:
            scope, wait = limited
            key = f"{scope}:{ask_ctx.caller_user_id if scope == 'user' else ask_ctx.channel_id}"
            loop_time = asyncio.get_running_loop().time()
            if scope == "user" and self._rate_notified.get(key, 0) <= loop_time:
                self._rate_notified[key] = loop_time + wait
                await msg.reply(f"You're asking too fast. Try again in {max(1, int(wait))}s.")
            return
        task = asyncio.create_task(self._answer(ctx, ask_ctx, question[:MAX_QUESTION_CHARS]))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # Moderator commands

    @command(name="aion")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("all_", display_name="global", aliases=["global", "g", "all", "a"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aion(self, ctx: CommandEvent, *, channel: RFChannel = "this", all_: bool = False):
        """Enable !ask in a town, or globally across all towns.

        Args:
            channel: Target town (defaults to the current channel).
            all_: Enable everywhere and clear any per-town overrides.
        """
        await self._set_switch(ctx, None if all_ else channel, True)

    @command(name="aion global", aliases=["aion all"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aion_global(self, ctx: CommandEvent):
        """Enable !ask globally and clear per-town overrides."""
        await self._set_switch(ctx, None, True)

    @command(name="aioff")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("all_", display_name="global", aliases=["global", "g", "all", "a"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aioff(self, ctx: CommandEvent, *, channel: RFChannel = "this", all_: bool = False):
        """Disable !ask in a town, or globally across all towns.

        Args:
            channel: Target town (defaults to the current channel).
            all_: Disable everywhere and clear any per-town overrides.
        """
        await self._set_switch(ctx, None if all_ else channel, False)

    @command(name="aioff global", aliases=["aioff all"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aioff_global(self, ctx: CommandEvent):
        """Disable !ask globally and clear per-town overrides."""
        await self._set_switch(ctx, None, False)

    @command(name="aiban")
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aiban(self, ctx: CommandEvent, user: str):
        """Ban a Twitch user from using !ask.

        Matches by both Twitch user ID (when resolvable) and username, and
        persists across restarts.

        Args:
            user: Twitch username to ban (with or without leading @).
        """
        login = user.lstrip("@").lower()
        if not TWITCH_LOGIN_RE.match(login):
            await ctx.message.reply(f"'{user}' is not a Twitch username.")
            return
        await self._ensure_loaded()
        user_id = await self._lookup_twitch_id(login)
        async with get_async_session() as session:
            await ban_ai_help_user(session, login, user_id, ctx.message.author_login)
        self._banned[login] = user_id
        logger.info(f"!ask banned {login} (id {user_id}) (by {ctx.message.author_login})")
        await ctx.message.reply(f"{login} can no longer use !ask.")

    @command(name="aiunban")
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aiunban(self, ctx: CommandEvent, user: str):
        """Remove a user from the !ask ban list.

        Args:
            user: Twitch username to unban (with or without leading @).
        """
        login = user.lstrip("@").lower()
        await self._ensure_loaded()
        async with get_async_session() as session:
            removed = await unban_ai_help_user(session, login)
        self._banned.pop(login, None)
        if not removed:
            await ctx.message.reply(f"{login} was not banned from !ask.")
            return
        logger.info(f"!ask unbanned {login} (by {ctx.message.author_login})")
        await ctx.message.reply(f"{login} can use !ask again.")

    @command(name="aibanlist", aliases=["aibanned"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aibanlist(self, ctx: CommandEvent):
        """Show all users banned from !ask (uploads a paste link if the list is long)."""
        await self._ensure_loaded()
        if not self._banned:
            await ctx.message.reply("No one is banned from !ask.")
            return
        names = sorted(self._banned)
        inline = ", ".join(names)
        if len(inline) <= BANLIST_INLINE_CHARS:
            await ctx.message.reply(f"Banned from !ask ({len(names)}): {inline}")
            return
        stamp = datetime.now(UTC).strftime("%d %B %Y %H:%M UTC")
        try:
            url = await upload_to_bin("\n".join([f"Banned from !ask ({len(names)}, {stamp}):", "", *names]))
        except Exception:
            logger.exception("Couldn't upload the !ask ban list")
            url = None
        shown = ", ".join(names[:10])
        await ctx.message.reply(f"Banned from !ask ({len(names)}): {shown}…" + (f" ✦ {url}" if url else ""))

    @command(name="aisync")
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aisync(self, ctx: CommandEvent, repo: Optional[str] = None):
        """Force an immediate sync of the game source clones and flag outdated knowledge base notes.

        Updates Ravenfall-Legacy to the latest release tag and fast-forwards
        RavenNest and RavenBot, then marks affected knowledge base notes stale.

        Args:
            repo: Optional single repo to sync (`ravenfall_legacy`, `ravennest`, or `ravenbot`). Omit to sync all.
        """
        if not self.service.settings.ai_help_enabled:
            await ctx.message.reply("AI help isn't turned on for this bot.")
            return
        names = self.service.syncer.names()
        if not names:
            await ctx.message.reply("No source repos are configured.")
            return
        if repo is not None and repo.lower() not in names:
            await ctx.message.reply(f"Unknown repo '{repo}'. Pick one of: {', '.join(names)}")
            return
        await ctx.message.reply("Syncing sources…")
        try:
            results = await self.service.force_sync(repo.lower() if repo else None)
        except Exception:
            logger.error("!aisync failed", exc_info=True)
            await ctx.message.reply("Sync failed, see the logs.")
            return
        parts = []
        flagged = 0
        for result, inval in results:
            parts.append(result.describe())
            if inval is not None:
                flagged += len(inval.flagged)
        await ctx.message.reply(f"{'; '.join(parts)}. {flagged} note(s) flagged stale.")

    @command(name="aistatus")
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aistatus(self, ctx: CommandEvent):
        """Show !ask on/off state, synced source versions, research queue, and remaining budgets."""
        await self._ensure_loaded()
        status = await self.service.status()
        here = "on" if self.is_enabled(ctx.message.room_id) else "off"
        everywhere = "on" if self._global_enabled else "off"
        parts = [f"!ask {here} here (global {everywhere})"]
        if not status["configured"]:
            parts.append("not configured: " + ", ".join(status["missing"]))
        versions = [
            f"{name} {v.get('ref') or ''} {(v.get('sha') or '')[:7]}".replace("  ", " ").strip()
            for name, v in status["versions"].items() if v.get("sha")
        ]
        parts.append("sources: " + (", ".join(versions) if versions else "none synced"))
        research = status["research"]
        if research is not None:
            active_jobs = research.get("active_jobs") or ([research["active"]] if research.get("active") else [])
            if active_jobs:
                shown = ", ".join(f"'{t[:40]}'" for t in active_jobs)
                active = f"running {len(active_jobs)}/{research.get('max_concurrency', 1)} ({shown})"
            else:
                active = "idle"
            parts.append(
                f"research {active}, {len(research['queued'])} queued, "
                f"budget {research['hourly_remaining']}/h {research['daily_remaining']}/day left"
            )
        else:
            parts.append("research off")
        if status["cooldown_s"]:
            parts.append(f"quota cooldown {status['cooldown_s']}s")
        await ctx.message.reply(" | ".join(parts))
