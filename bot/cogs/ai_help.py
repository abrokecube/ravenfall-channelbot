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

from bot.ai_help.memory import GLOBAL_SCOPE, MemoryError
from bot.ai_help.service import SESSION_LIMIT_REPLY, STEER_LIMIT_REPLY, AiHelpService
from bot.ai_help.types import AskContext, AskSession, RouteDecision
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
    load_ai_help_trusted_users,
    save_ai_help_switch,
    trust_ai_help_user,
    unban_ai_help_user,
    untrust_ai_help_user,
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

    - **Knowledge base & live data:** Answers draw from a maintained Markdown knowledge base as well as live town, global, and character data — active boosts, islands, events, stream quests, scroll queue, shared stock, restart countdown, your own credit balance, global highscores, hero leaderboards, live game version, marketplace listings/valuations, player stats, character profiles, and item info/redeemables/prices.
    - **Bot command helptext:** The helper reads this bot's own live command help — exact syntax, arguments, flags, aliases, cooldowns, and who may run each command — straight from the registered commands, plus per-feature guides, so answers about the bot's commands are always current.
    - **Specialist delegation:** For anything complex, the helper splits the work across specialist lookups — fast live-data queries and slower background code checks — runs several at once, and can steer, re-ask, or cancel them mid-question if you change your mind (just send another !ask follow-up).
    - **Automatic deep code lookups & audits:** If a game or bot mechanic isn't in the knowledge base yet (or the note is flagged outdated after a patch), the bot searches the game, RavenNest, and RavenBot source code in the background, saves a new note, and pings you in chat when it's ready. If the bot said something wrong, ask it to audit its knowledge (or use `!aiaudit`) to verify and fix the note against the source code. While a code check runs for minutes, the bot replies right away that it's checking and follows up with the verified answer.
    - **Earlier sessions:** The helper remembers earlier !ask exchanges in the same channel, including full documents it published — so follow-ups like "add crafting costs to that table" work on your previous answer. Other viewers' credit balances from those exchanges stay private.
    - **Trusted stream memories:** Moderators and trusted regulars (`!aitrust`) can tell the bot to remember, update, or forget channel-specific or global (shared across every channel) stream/community context outside the game code (always-on rules/persona, recall-on-demand quirks/lore, or temporary notices that auto-delete when they expire). All viewers benefit from recalled memories; inspect or remove them with `!aimemories` (`!aimemories global` / `!aimemories channel`) and `!aiforget`.
    - **Long answers:** When an answer is too long for chat (such as a list, table, or guide), the bot drafts a Markdown document and publishes it to a paste link when sending its reply.

    **Limits & Moderation**

    - **Rate limits:** Up to 3 questions per minute per user and 5 per minute per channel; up to 3 questions may be worked on at once, plus up to 3 more parked waiting on background code checks. Deep code lookups and audits also have a per-user cooldown and a shared hourly/daily budget.
    - **Status:** Anyone can check `!aistatus` to see if `!ask` is enabled, synced source/wiki versions, active research jobs, and remaining budgets.
    - **Moderator controls:** Turn `!ask` on or off per town or globally (`!aion`, `!aioff`, `!aion global`, `!aioff global`), manage bans (`!aiban`, `!aiunban`, `!aibanlist`) and trusted users (`!aitrust`, `!aiuntrust`, `!aitrustlist`), manage memories (`!aimemories`, `!aiforget`), trigger audits (`!aiaudit`), or force a source sync (`!aisync`).

    **Examples**

    ```text
    !ask how does dungeon loot work?
    !ask what's my woodcutting level and what boost is active in this town?
    !ask check the game code for the exact sailing exp formula
    !ask add crafting costs to that mining gear table you made me
    ```
    """

    def __init__(self, event_manager, *, service: AiHelpService | None = None):
        super().__init__(event_manager)
        self.service = service or AiHelpService(get_settings(), self.global_context, event_manager=event_manager)
        self._global_enabled = True
        self._town_enabled: dict[str, bool] = {}
        self._banned: dict[str, str | None] = {}
        self._trusted: dict[str, str | None] = {}
        self._loaded = False
        self._tasks: set[asyncio.Task] = set()
        self._rate_notified: dict[str, float] = {}

    async def setup(self):
        await self.service.start()

    async def stop(self):
        await self.service.stop()

    # Switches, bans and trusted users

    async def _ensure_loaded(self) -> None:
        """Loads the saved switches, bans and trusted users once. On a database error, retries next time."""
        if self._loaded:
            return
        try:
            async with get_async_session() as session:
                saved = await load_ai_help_switches(session)
                banned = await load_ai_help_banned_users(session)
                trusted = await load_ai_help_trusted_users(session)
        except Exception:
            logger.error("Failed to load !ask switches", exc_info=True)
            return
        self._global_enabled = saved.pop(AI_HELP_SWITCH_GLOBAL, True)
        self._town_enabled = saved
        self._banned = banned
        self._trusted = trusted
        self._loaded = True

    def is_enabled(self, channel_id: str | int) -> bool:
        """Whether `!ask` is on in `channel_id`."""
        return self._town_enabled.get(str(channel_id), self._global_enabled)

    def is_banned(self, login: str, user_id: str | int | None) -> bool:
        """Whether this user is banned from `!ask`, by id or by login."""
        if login and login.lower() in self._banned:
            return True
        return user_id is not None and str(user_id) in {i for i in self._banned.values() if i}

    def is_trusted(self, login: str, user_id: str | int | None, roles: set[UserRole]) -> bool:
        """Whether this user can create, edit, or delete bot memories."""
        if _highest_role(roles).level() >= UserRole.MODERATOR.level():
            return True
        if login and login.lower() in self._trusted:
            return True
        return user_id is not None and str(user_id) in {i for i in self._trusted.values() if i}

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
            is_trusted=self.is_trusted(msg.author_login, msg.author_id, msg.author_roles),
        )

    async def _answer(
        self,
        ctx: CommandEvent,
        ask_ctx: AskContext,
        question: str,
        session: AskSession,
        *,
        route_decision: RouteDecision | None = None,
    ) -> None:
        try:
            outcome = await self.service.ask(
                ask_ctx,
                question,
                on_preliminary=ctx.message.reply,
                on_deferred=ctx.message.reply,
                session=session,
                route_decision=route_decision,
            )
            reply_fn = session.latest_reply() or ctx.message.reply
            for i, part in enumerate(outcome.messages()):
                if i == 0:
                    await reply_fn(part)
                else:
                    await ctx.message.send(part)
        except Exception:
            logger.error("!ask background task failed", exc_info=True)
        finally:
            self.service.release_session(ask_ctx, session)

    async def _route_and_answer(
        self,
        ctx: CommandEvent,
        ask_ctx: AskContext,
        question: str,
    ) -> None:
        try:
            status, session, decision = await self.service.route_or_begin(
                ask_ctx,
                question,
                reply_fn=ctx.message.reply,
            )
            if status == "steered":
                return
            if status == "limit_reached":
                await ctx.message.reply(STEER_LIMIT_REPLY)
                return
            if status == "session_limit_reached" or session is None:
                await ctx.message.reply(SESSION_LIMIT_REPLY)
                return
            await self._answer(ctx, ask_ctx, question, session, route_decision=decision)
        except Exception:
            logger.error("!ask session routing failed", exc_info=True)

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
        clean_q = question[:MAX_QUESTION_CHARS]
        session = self.service.try_open_if_idle(ask_ctx, clean_q, reply_fn=msg.reply)
        if session is not None:
            task = asyncio.create_task(self._answer(ctx, ask_ctx, clean_q, session))
        else:
            task = asyncio.create_task(self._route_and_answer(ctx, ask_ctx, clean_q))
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
        """Force an immediate sync of game source clones (or the Ravenfall wiki mirror).

        Updates Ravenfall-Legacy to the latest release tag and fast-forwards
        RavenNest and RavenBot, then marks affected knowledge base notes stale.
        Pass `wiki` to force a Ravenfall wiki refresh instead.

        Args:
            repo: Optional target to sync (`ravenfall_legacy`, `ravennest`, `ravenbot`, or `wiki`). Omit to sync all code repos.
        """
        if not self.service.settings.ai_help_enabled:
            await ctx.message.reply("AI help isn't turned on for this bot.")
            return
        if repo is not None and repo.lower() == "wiki":
            if self.service.wiki_refresher is None:
                await ctx.message.reply("Wiki sync isn't enabled (set AI_HELP_WIKI_ENABLED=true and AI_HELP_KB_DIR).")
                return
            await ctx.message.reply("Syncing Ravenfall wiki…")
            try:
                wiki_result = await self.service.refresh_wiki()
            except Exception:
                logger.error("!aisync wiki failed", exc_info=True)
                await ctx.message.reply("Wiki sync failed, see the logs.")
                return
            await ctx.message.reply(wiki_result.describe())
            return
        names = self.service.syncer.names()
        if not names:
            await ctx.message.reply("No source repos are configured.")
            return
        if repo is not None and repo.lower() not in names:
            options = [*names, "wiki"] if self.service.wiki_refresher is not None else names
            await ctx.message.reply(f"Unknown repo '{repo}'. Pick one of: {', '.join(options)}")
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
    async def aistatus(self, ctx: CommandEvent):
        """Show !ask on/off state, synced source versions, wiki status, research queue, and remaining budgets."""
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
        wiki = status.get("wiki")
        if wiki is not None:
            wiki_bits = [f"wiki {wiki['page_count']} pages"]
            if wiki.get("last_commit"):
                wiki_bits.append(str(wiki["last_commit"])[:7])
            if wiki.get("last_refresh"):
                wiki_bits.append(f"refreshed {wiki['last_refresh']}")
            if wiki.get("last_error"):
                wiki_bits.append(f"error: {str(wiki['last_error'])[:40]}")
            parts.append(" ".join(wiki_bits))
        else:
            parts.append("wiki off")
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

    # Trusted users, memories and audits

    @command(name="aitrust")
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aitrust(self, ctx: CommandEvent, user: str):
        """Allow a Twitch user to add, edit, or delete AI help stream memories.

        Moderators, broadcasters, and bot admins are already trusted automatically.

        Args:
            user: Twitch username to trust (with or without leading @).
        """
        login = user.lstrip("@").lower()
        if not TWITCH_LOGIN_RE.match(login):
            await ctx.message.reply(f"'{user}' is not a Twitch username.")
            return
        await self._ensure_loaded()
        user_id = await self._lookup_twitch_id(login)
        async with get_async_session() as session:
            await trust_ai_help_user(session, login, user_id, ctx.message.author_login)
        self._trusted[login] = user_id
        logger.info(f"!ask trusted {login} (id {user_id}) (by {ctx.message.author_login})")
        await ctx.message.reply(f"{login} is now trusted to manage bot memories.")

    @command(name="aiuntrust")
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aiuntrust(self, ctx: CommandEvent, user: str):
        """Remove a user from the AI help trusted list.

        Args:
            user: Twitch username to remove (with or without leading @).
        """
        login = user.lstrip("@").lower()
        await self._ensure_loaded()
        async with get_async_session() as session:
            removed = await untrust_ai_help_user(session, login)
        __ = self._trusted.pop(login, None)
        if not removed:
            await ctx.message.reply(f"{login} was not on the trusted list.")
            return
        logger.info(f"!ask untrusted {login} (by {ctx.message.author_login})")
        await ctx.message.reply(f"{login} is no longer on the trusted list.")

    @command(name="aitrustlist", aliases=["aitrusted"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aitrustlist(self, ctx: CommandEvent):
        """Show all users explicitly trusted to manage bot memories."""
        await self._ensure_loaded()
        if not self._trusted:
            await ctx.message.reply("No extra trusted users (moderators and admins are trusted automatically).")
            return
        names = sorted(self._trusted)
        inline = ", ".join(names)
        if len(inline) <= BANLIST_INLINE_CHARS:
            await ctx.message.reply(f"Trusted users ({len(names)}): {inline}")
            return
        stamp = datetime.now(UTC).strftime("%d %B %Y %H:%M UTC")
        try:
            url = await upload_to_bin("\n".join([f"AI help trusted users ({len(names)}, {stamp}):", "", *names]))
        except Exception:
            logger.exception("Couldn't upload the !ask trusted list")
            url = None
        shown = ", ".join(names[:10])
        await ctx.message.reply(f"Trusted users ({len(names)}): {shown}…" + (f" ✦ {url}" if url else ""))

    @command(name="aimemories", aliases=["aimemory"])
    async def aimemories(self, ctx: CommandEvent, scope: Optional[str] = None):
        """List active always-on and recallable memories (trusted users only).

        Args:
            scope: Optional filter: `global` (shared across all channels), `channel` (this channel only), or omit for both.
        """
        await self._ensure_loaded()
        msg = ctx.message
        if not self.is_trusted(msg.author_login, msg.author_id, msg.author_roles):
            await msg.reply("Only trusted stream members can inspect memories.")
            return
        scope_norm = (scope or "").strip().lower()
        if scope_norm in ("", "all"):
            entries = await self.service.memory.list_for_channel(str(msg.room_id))
            title_scope = msg.room_name
            empty_msg = "No active memories for this channel (including global)."
        elif scope_norm in ("global", "g"):
            entries = await self.service.memory.list_global()
            title_scope = "global"
            empty_msg = "No active global memories."
        elif scope_norm in ("channel", "c", "local"):
            entries = await self.service.memory.list_for_channel(str(msg.room_id), include_global=False)
            title_scope = f"{msg.room_name} (channel only)"
            empty_msg = "No active channel-specific memories for this channel."
        else:
            await msg.reply("Unknown scope. Use !aimemories, !aimemories global, or !aimemories channel.")
            return
        if not entries:
            await msg.reply(empty_msg)
            return
        summary_items = []
        detail_lines = [f"# AI Help Memories for {title_scope}", ""]
        for label, kind in (("Always-on", "always"), ("Recall", "recall")):
            group = [e for e in entries if e.kind == kind]
            if not group:
                continue
            detail_lines.append(f"## {label} ({len(group)})")
            detail_lines.append("")
            for e in group:
                tags = []
                if e.scope == GLOBAL_SCOPE:
                    tags.append("global")
                if e.expires_at is not None:
                    tags.append(f"expires {e.expires_at.strftime('%Y-%m-%d %H:%M UTC')}")
                suffix = f" ({', '.join(tags)})" if tags else ""
                summary_items.append(f"#{e.id} [{kind}] {e.topic}{suffix}")
                by = f" — updated by {e.updated_by}" if e.updated_by else ""
                detail_lines.append(f"- **#{e.id} {e.topic}**{suffix}: {e.content}{by}")
            detail_lines.append("")
        inline = "; ".join(summary_items)
        if len(inline) <= BANLIST_INLINE_CHARS:
            await msg.reply(f"Memories ({len(entries)}): {inline}")
            return
        try:
            url = await upload_to_bin("\n".join(detail_lines), markdown=True, title=f"Memories: {title_scope}")
        except Exception:
            logger.exception("Couldn't upload AI help memories")
            url = None
        shown = "; ".join(summary_items[:4])
        await msg.reply(f"Memories ({len(entries)}): {shown}…" + (f" {url}" if url else ""))

    @command(name="aiforget")
    async def aiforget(self, ctx: CommandEvent, memory_id: int):
        """Delete a channel or global stream memory by its numeric ID (trusted users only).

        Args:
            memory_id: Numeric memory ID shown in !aimemories.
        """
        await self._ensure_loaded()
        msg = ctx.message
        if not self.is_trusted(msg.author_login, msg.author_id, msg.author_roles):
            await msg.reply("Only trusted stream members can delete memories.")
            return
        allowed = {str(msg.room_id), GLOBAL_SCOPE}
        try:
            deleted = await self.service.memory.delete(memory_id, allowed_scopes=allowed)
        except MemoryError as exc:
            await msg.reply(str(exc))
            return
        if not deleted:
            await msg.reply(f"No active memory #{memory_id}.")
            return
        logger.info(f"!aiforget #{memory_id} in {msg.room_name} (by {msg.author_login})")
        await msg.reply(f"Forgot memory #{memory_id}.")

    @command(name="aiaudit")
    @parameter("topic", greedy=True)
    async def aiaudit(self, ctx: CommandEvent, topic: Optional[str] = None):
        """Audit the bot's knowledge on a topic against the game/bot source code (trusted users only).

        Args:
            topic: The topic and/or what seemed wrong (no quotes needed).
        """
        if not self.service.settings.ai_help_enabled:
            await ctx.message.reply("AI help isn't turned on for this bot.")
            return
        await self._ensure_loaded()
        msg = ctx.message
        if not self.is_trusted(msg.author_login, msg.author_id, msg.author_roles):
            await msg.reply("Only trusted stream members can run !aiaudit directly (anyone can ask via !ask).")
            return
        clean = " ".join((topic or "").split())[:MAX_QUESTION_CHARS]
        if not clean:
            await msg.reply("Give a topic to audit, e.g. !aiaudit dungeon auto-join cost")
            return
        ask_ctx = self._context(ctx)
        ticket = self.service.submit_audit(
            clean,
            clean,
            None,
            ask_ctx,
            f"!aiaudit {clean}",
            "",
            bypass_user_cooldown=True,
        )
        if ticket.status == "queued":
            await msg.reply("Auditing my notes against the code now. I'll reply when I've checked it.")
        elif ticket.status == "already_in_progress":
            await msg.reply("Already auditing that topic — I'll ping you when it's done.")
        elif ticket.status == "budget_exhausted":
            await msg.reply("Code-check budget is used up for now. Try again later.")
        elif ticket.status == "busy":
            await msg.reply("The code-check queue is full right now. Try again in a minute.")
        else:
            await msg.reply("Code auditing isn't available right now.")
