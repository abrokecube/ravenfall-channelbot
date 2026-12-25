"""AI help cog: `!ask` plus its moderator commands.

`!ask` never blocks the command dispatcher: it checks bans, switches and rate limits,
then answers in a background task on the same loop. The on/off switches are saved in
the database like `!control`'s (`bot/cogs/control.py`). With nothing saved `!ask` is on,
because `AI_HELP_ENABLED` is already the opt-in. Bans are the bot's command bans
(`bot/commands/bans.py`): one from `ask` covers everything a viewer does with it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import UTC, datetime
from dataclasses import dataclass, replace
from typing import Awaitable, Callable, Optional

from bot.ai_help.chat_transcript import (
    MAX_LOOKBACK_S,
    sessions_hint,
    PasteCache,
    RunningItem,
    Scope,
    build_conversations,
    clock,
    conversation_status,
    day_label,
    find_by_time,
    job_status,
    parse_since,
    parse_when,
    queued_standalone,
    last_range_text,
    live_link,
    render_paste,
    render_single,
    research_estimate,
    running_line,
    scope_label,
    select,
    span_text,
)
from bot.ai_help.memory import GLOBAL_SCOPE, MemoryError
from bot.ai_help.sanitize import AI_PREFIX, TWITCH_MAX_MESSAGE, sanitize, utf16_len
from bot.ai_help.service import (
    MAX_CONCURRENT_SESSIONS_PER_USER,
    MAX_WAITING_SESSIONS_PER_USER,
    SESSION_LIMIT_REPLY,
    STEER_LIMIT_REPLY,
    STEERING_REPLY,
    THINKING_REPLY,
    AiHelpService,
    ReplyTarget,
    quote_reply,
)
from bot.ai_help.types import AskContext, AskSession, RouteDecision
from bot.ai_help.user_prefs import UserPrefError, pref_owner
from bot.chatplayer import player_of
from bot.commands.bans import FoundUser, find_user, lookup_twitch_id
from bot.commands.checks import MinPermissionLevel
from bot.commands.cog import Cog
from bot.commands.converters import AccountName, RFChannelConverter
from bot.commands.decorators import checks, command, cooldown, on_message, parameter
from bot.commands.enums import BucketType, UserRole
from bot.commands.events import CommandEvent, KickMessageEvent, KickRedemptionEvent, MessageEvent
from bot.commands.exceptions import CommandError
from bot.config import KICK, TWITCH, get_settings
from bot.identity import UserChange, chat_platform, is_bot, platform_of, subscribe
from bot.kick.messages import IncomingMessage, RepliedTo
from bot.ravenfallchannel import RFChannel
from database.session import get_async_session
from database.utils import (
    AI_HELP_SWITCH_GLOBAL,
    clear_town_ai_help_switches,
    load_ai_help_switches,
    load_ai_help_trusted_users,
    save_ai_help_switch,
    trust_ai_help_user,
    untrust_ai_help_user,
)
from utils.utils import upload_to_bin

logger = logging.getLogger(__name__)

TWITCH_LOGIN_RE = re.compile(r"^[a-z0-9_]{1,25}$")
MAX_QUESTION_CHARS = 400
BANLIST_INLINE_CHARS = 350
# What a ban from `!ask` is saved as in the command bans.
BAN_TARGET = "ask"
# `!aisessions` and `!aisession` reply with one chat message.
SESSIONS_LINE_BUDGET = TWITCH_MAX_MESSAGE
# How long `!ask` waits for the game to say who a Kick chatter's player is
PLAYER_WAIT = 4


def _cut_items(items: list[str], room: int) -> str:
    """As many whole `items` as fit in `room` characters, joined with "; " (at least the first, cut)."""
    out = ""
    for item in items:
        nxt = f"{out}; {item}" if out else item
        if len(nxt) > room:
            break
        out = nxt
    return out or items[0][: max(10, room)]


def _highest_role(roles: set[UserRole]) -> UserRole:
    return max(roles or {UserRole.USER}, key=lambda r: r.level())


def _format_rate(limit: int, window_seconds: int) -> str:
    """Format a sliding-window rate limit like '3/min' or '5/2 min'."""
    if window_seconds == 60:
        return f"{limit}/min"
    if window_seconds == 3600:
        return f"{limit}/hr"
    if window_seconds > 60 and window_seconds % 60 == 0:
        return f"{limit}/{window_seconds // 60} min"
    return f"{limit}/{window_seconds}s"


def _format_model_health(name: str, health: dict) -> str:
    """One model's speed for !aistatus, like 'go/glm-5.1 52tps 1.2s' or 'zen/kimi-k2.5 31tps SLOW skip 120s'."""
    bits = [name]
    if health.get("avg_tps") is not None:
        bits.append(f"{health['avg_tps']:g}tps")
    if health.get("avg_ttft_s") is not None:
        bits.append(f"{health['avg_ttft_s']:g}s")
    if health.get("slow"):
        bits.append("SLOW")
    if health.get("degraded_s"):
        bits.append(f"skip {health['degraded_s']}s ({health.get('last_reason') or 'failing'})")
    if health.get("cutoffs"):
        bits.append(f"{health['cutoffs']} cut")
    return " ".join(bits)


def _format_cooldown(seconds: int) -> str:
    """Format a cooldown duration like '5-minute' or '90s'."""
    if seconds == 3600:
        return "1-hour"
    if seconds > 3600 and seconds % 3600 == 0:
        return f"{seconds // 3600}-hour"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{seconds // 60}-minute"
    return f"{seconds}s"


_IRC_TAG_ESCAPES = {"s": " ", ":": ";", "\\": "\\", "r": "\r", "n": "\n"}
_COMMAND_RE = re.compile(r"^[!?][^\s!?]")
_ASK_RE = re.compile(r"^!ask\b\s*", re.IGNORECASE)


@dataclass(frozen=True)
class ReplyParent:
    """The bot's chat line that a reply answers.

    Attributes:
        text: The line's text. The vendored IRC parser cuts tag values at the
            first `=`, so this can be the start of the line only.
        ai_prefixed: Whether it starts with `[AI]`, the first line of an answer.
    """

    text: str
    ai_prefixed: bool


def unescape_irc_tag(value: str) -> str:
    """An IRC tag value with its escapes (a backslash and `s` for a space, and so on) undone."""
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\":
            if i + 1 < len(value):
                out.append(_IRC_TAG_ESCAPES.get(value[i + 1], value[i + 1]))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def kick_reply(event: MessageEvent) -> RepliedTo | None:
    """The message that a Kick message replies to."""
    data = getattr(event, "data", None)
    return data.reply if isinstance(data, IncomingMessage) else None


def _is_bots(event: KickMessageEvent, reply: RepliedTo) -> bool:
    sender = reply.sender_id
    return sender is not None and (is_bot(sender.platform, sender.id) or sender.id == event.kick.bot_kick_id)


def reply_parent_of(event: MessageEvent) -> ReplyParent | None:
    """The bot's own chat line that `event` replies to, or None.

    Only the first line of an answer starts with `[AI]`; a reply to any other bot
    line counts only if `AiHelpService.find_replied_session` matches it.
    """
    if isinstance(event, KickMessageEvent):
        reply = kick_reply(event)
        if reply is None or event.data.is_own or not _is_bots(event, reply) or not reply.text.strip():
            return None
        text = reply.text.strip()
        return ReplyParent(text, text.startswith(AI_PREFIX.strip()))
    data = getattr(event, "data", None)
    parent_user = getattr(data, "reply_parent_user_id", None)
    bot_id = getattr(event, "bot_user_id", None)
    if not parent_user or not bot_id or str(parent_user) != str(bot_id):
        return None
    if str(getattr(event, "author_id", "")) == str(bot_id):
        return None
    body = getattr(data, "reply_parent_msg_body", None)
    if not isinstance(body, str) or not body:
        return None
    text = unescape_irc_tag(body).strip()
    if not text:
        return None
    return ReplyParent(text, text.startswith(AI_PREFIX.strip()))


def reply_ids(event: MessageEvent) -> tuple[str | None, str | None]:
    """`(parent id, thread root id)` of a reply; both None for a plain message. Kick doesn't say the root."""
    if (reply := kick_reply(event)) is not None:
        return reply.message_id or None, None
    data = getattr(event, "data", None)
    parent = getattr(data, "reply_parent_msg_id", None)
    root = getattr(data, "reply_thread_parent_msg_id", None)
    return (
        parent if isinstance(parent, str) and parent else None,
        root if isinstance(root, str) and root else None,
    )


def parent_is_bot_or_author(event: MessageEvent) -> bool:
    """Whether the message `event` replies to was sent by the bot or by `event`'s author."""
    if (reply := kick_reply(event)) is not None:
        return _is_bots(event, reply) or reply.sender_id == event.data.sender_id
    parent_user = getattr(getattr(event, "data", None), "reply_parent_user_id", None)
    if not parent_user:
        return False
    return str(parent_user) in {str(getattr(event, "bot_user_id", "")), str(getattr(event, "author_id", ""))}


def reply_question(text: str, parent_login: str | None) -> str | None:
    """The question in a reply, without Twitch's leading `@bot` mention; None for a command."""
    text = " ".join(text.split())
    if parent_login and text.lower().startswith(f"@{parent_login.lower()}"):
        text = text[len(parent_login) + 1:].lstrip(" ,:")
    ask = _ASK_RE.match(text)
    if ask is not None:
        text = text[ask.end():]
    elif _COMMAND_RE.match(text):
        return None
    return text or None


def _trust_key(user: FoundUser) -> str:
    """What the trusted list has a user under. A Twitch login has no colon."""
    return f"{KICK}:{user.login}" if user.platform == KICK else user.login


class AiHelpCog(Cog):
    """`!ask` and the commands that manage it."""

    @property
    def help_doc(self) -> str:
        """Render the AI Help guide using the live configured rate limits."""
        service = getattr(self, "service", None)
        s = service.settings if service is not None else get_settings()
        user_rate = _format_rate(s.ai_help_user_rate_limit, s.ai_help_user_rate_window_seconds)
        channel_rate = _format_rate(s.ai_help_channel_rate_limit, s.ai_help_channel_rate_window_seconds)
        deep_parts: list[str] = []
        if s.ai_help_deep_user_cooldown_seconds > 0:
            deep_parts.append(f"a {_format_cooldown(s.ai_help_deep_user_cooldown_seconds)} per-user cooldown")
        deep_parts.append(
            f"a shared hourly/daily budget ({s.ai_help_deep_hourly_limit}/hr, {s.ai_help_deep_daily_limit}/day)"
        )
        deep_text = " and ".join(deep_parts)
        return f"""
        Ask the bot questions about Ravenfall, this bot's commands, or the stream: `!ask <question>`.

        **What It Can Do**

        - **Game, bot & live info:** Answers questions about Ravenfall mechanics, bot commands, and live town, player, item, and marketplace data (including your own credit balance).
        - **History & trends:** Answers questions about the past from recorded stats: EXP per hour, levels gained over a day or week, dungeons and raids finished, and town trends like player counts and desync.
        - **Source-code checks:** If a mechanic isn't known yet or looks outdated, it checks the game/bot source code in the background and pings you when the verified answer is ready. You can also ask it to double-check something (or use `!aiaudit` if trusted).
        - **Follow-ups & long answers:** Remembers your recent `!ask` conversations — send another `!ask`, or reply to one of its answers in chat, to follow up or adjust an in-progress question. Follow-ups work in any of the bot's channels: a conversation started in one channel carries on in another, and the answer comes where you asked. Long tables, charts, or guides are shared as a web link.
        - **Stream memories:** Mods and trusted regulars (`!aitrust`) can ask the bot to remember channel-specific or global stream notes, and inspect or remove them with `!aimemories` and `!aiforget`.
        - **Your preferences:** Anyone can ask it to remember things about themselves, in every channel: pronouns, a nickname, your timezone, your main character or town, or how short you like answers (`!ask remember I'm in EST`). See them with `!aiprefs` and remove one (or `all`) with `!aiforgetpref`.
        - **Past conversations & memories:** `!aisessions` shows running questions and links a live page of your `!ask` conversations from the last 24 hours across all channels (including tool steps; stays live for 24 hours). Filter with `--since=3d` (up to 7 days), `--search=sailing`, `@user`, or `--all`. `!aisession` opens your latest conversation (or pass a UTC start time like `!aisession 14:32`). `!aimemories` links the channel's saved bot memories.

        **Limits & Controls**

        - **Rate limits:** Up to {user_rate} per user and {channel_rate} per channel (at most {MAX_CONCURRENT_SESSIONS_PER_USER} active questions per user at once, plus up to {MAX_WAITING_SESSIONS_PER_USER} waiting on code checks). Deep code checks also have {deep_text}.
        - **Status & moderation:** Check `!aistatus` for enabled/disabled state and remaining budgets. Mods can toggle `!ask` (`!aion`/`!aioff`, or `!aienable`/`!aidisable`), ban users (`!aiban`), manage trusted users (`!aitrust`), and force source/wiki syncs (`!aisync`).

        **Examples**

        ```text
        !ask how does dungeon loot work?
        !ask what's my woodcutting level and what boost is active in this town?
        !ask check the game code for the exact sailing exp formula
        !ask remember my pronouns are they/them
        !aiprefs
        !aiforgetpref timezone
        !aisessions --since=3d
        !aisession
        ```
        """

    def __init__(self, event_manager, *, service: AiHelpService | None = None):
        super().__init__(event_manager)
        self.service = service or AiHelpService(get_settings(), self.global_context, event_manager=event_manager)
        self._global_enabled = True
        self._town_enabled: dict[str, bool] = {}
        self._trusted: dict[str, str | None] = {}  # by login ("kick:<login>" for a Kick one), with their ids
        subscribe(self._user_changed)
        self._loaded = False
        self._tasks: set[asyncio.Task] = set()
        self._rate_notified: dict[str, float] = {}
        self._pastes = PasteCache(self._upload_transcript)
        self.service.ai_channels = self._ai_channels

    async def setup(self):
        await self.service.start()

    async def stop(self):
        await self.service.stop()

    # Switches and trusted users

    async def _ensure_loaded(self) -> None:
        """Loads the saved switches and trusted users once. On a database error, retries next time."""
        if self._loaded:
            return
        try:
            async with get_async_session() as session:
                saved = await load_ai_help_switches(session)
                trusted = await load_ai_help_trusted_users(session)
        except Exception:
            logger.error("Failed to load !ask switches", exc_info=True)
            return
        self._global_enabled = saved.pop(AI_HELP_SWITCH_GLOBAL, True)
        self._town_enabled = saved
        self._trusted = trusted
        self._loaded = True

    def _ai_channels(self) -> list[tuple[str, str | None]]:
        """The channels `!ask` is on in, as `(login, room id)`: joined rooms, and rooms switched on by id."""
        out: list[tuple[str, str | None]] = []
        seen: set[str] = set()
        chat = self.global_context.twitch_chat
        for name, room in list((getattr(chat, "room_cache", None) or {}).items()):
            room_id = str(getattr(room, "room_id", "") or "")
            if room_id and self.is_enabled(room_id):
                out.append((str(name).lower(), room_id))
                seen.add(room_id)
        for room_id, enabled in self._town_enabled.items():
            if enabled and room_id not in seen:
                out.append(("", room_id))
        return out

    def is_enabled(self, channel_id: str | int) -> bool:
        """Whether `!ask` is on in `channel_id`."""
        return self._town_enabled.get(str(channel_id), self._global_enabled)

    def _user_changed(self, change: UserChange) -> None:
        """Who was trusted under the id of a Kick user goes on being trusted under their Twitch id."""
        if change.merged:
            self._trusted = {
                login: str(change.new_id) if user_id == str(change.old_id) else user_id
                for login, user_id in self._trusted.items()
            }

    def is_banned(self, login: str, user_id: str | int | None, platform: str | None = None) -> bool:
        """Whether this user is banned from `!ask`. `platform` is the login's, by default the id's."""
        return self.global_context.command_bans.is_banned(login, user_id, BAN_TARGET, platform)

    def is_trusted(
        self, login: str, user_id: str | int | None, roles: set[UserRole], platform: str | None = None,
    ) -> bool:
        """Whether this user can create, edit, or delete bot memories. `platform` is as for `is_banned`."""
        if _highest_role(roles).level() >= UserRole.MODERATOR.level():
            return True
        # Kick chatters always have an id, and their name may be a trusted Twitch user's
        if login and (platform or platform_of(user_id)) == TWITCH and login.lower() in self._trusted:
            return True
        return user_id is not None and str(user_id) in {i for i in self._trusted.values() if i}

    async def _set_switch(self, ctx: CommandEvent, channel: RFChannel | None, enabled: bool) -> None:
        await self._ensure_loaded()
        word = "enabled" if enabled else "disabled"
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
        return await lookup_twitch_id(self.global_context, login)

    async def _find_user(self, msg: MessageEvent, user: str) -> FoundUser | None:
        """The user a command names. Replies and returns None when that isn't one."""
        try:
            return await find_user(
                self.global_context, user, prefer=chat_platform(msg), twitch_lookup=self._lookup_twitch_id,
            )
        except CommandError as e:
            await msg.reply(f"{e}.")
            return None

    # Chat history

    @on_message(lambda e: True)
    async def record_chat(self, ctx: MessageEvent, _result: bool):
        """Feeds each chat message to the local chat log. The bot's own come back from Kick too."""
        service = self.service
        if not service.settings.ai_help_enabled or isinstance(ctx, KickRedemptionEvent):
            return
        try:
            data = getattr(ctx, "data", None)
            sent = getattr(data, "sent_timestamp", None)
            reply_to = getattr(data, "reply_parent_msg_id", None)
            if isinstance(data, IncomingMessage):
                sent, reply_to = data.sent_at.timestamp(), reply_ids(ctx)[0]
            __ = service.record_chat_message(
                str(ctx.room_id), ctx.room_name, ctx.author_login,
                str(ctx.author_id) if ctx.author_id else None,
                ctx.text or "", ctx.id,
                author_name=ctx.author_name,
                reply_to_message_id=reply_to if isinstance(reply_to, str) else None,
                timestamp=float(sent) if isinstance(sent, (int, float)) and sent > 0 else None,
            )
        except Exception:
            logger.warning("Couldn't record a chat line for !ask", exc_info=True)

    # !ask

    def _context(self, msg: MessageEvent) -> AskContext:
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
            is_trusted=self.is_trusted(msg.author_login, msg.author_id, msg.author_roles, chat_platform(msg)),
            platform=chat_platform(msg),
        )

    async def _with_player(self, msg: MessageEvent, ask_ctx: AskContext) -> AskContext:
        """`ask_ctx` with the caller's player in the town, which on Kick their name doesn't say."""
        if ask_ctx.platform != KICK or not ask_ctx.is_managed_town:
            return ask_ctx
        town = self.global_context.ravenfall_manager.get_channel(channel_id=msg.room_id)
        try:
            player = await player_of(
                town, ask_ctx.caller_user_id, msg.author_login, KICK,
                timeout=PLAYER_WAIT, suppress_timeout_error=True,
            )
        except Exception:
            logger.warning("Couldn't find the player of a Kick chatter for !ask", exc_info=True)
            player = None
        return replace(ask_ctx, player_name=player["name"]) if player else ask_ctx

    def _recording(
        self,
        ask_ctx: AskContext,
        session: AskSession,
        send_fn: Callable[[str], Awaitable[None]],
    ) -> Callable[[str], Awaitable[None]]:
        """`send_fn`, also remembering each line for `session` so Twitch replies to it find the session.

        Each line is recorded in the session's transcript (`chat_sent`) too, unless
        `send_fn` already records it (the session's own reply function).
        """
        records = getattr(send_fn, "records_chat", False)

        async def send(text: str) -> None:
            self.service.remember_session_reply(ask_ctx, session, text)
            await send_fn(text)
            if not records:
                session.record_chat(text)

        send.records_chat = True  # type: ignore[attr-defined]
        return send

    async def _answer(
        self,
        msg: MessageEvent,
        ask_ctx: AskContext,
        question: str,
        session: AskSession,
        *,
        route_decision: RouteDecision | None = None,
    ) -> None:
        try:
            self.service.remember_session_message(ask_ctx, session, msg.id)
            if self.service.breaker.retry_after() <= 0:
                await msg.send(THINKING_REPLY)
                session.record_chat(THINKING_REPLY)
            reply = self._recording(ask_ctx, session, msg.reply)
            outcome = await self.service.ask(
                ask_ctx,
                question,
                on_update=reply,
                on_deferred=reply,
                session=session,
                route_decision=route_decision,
            )
            # Every part of a split answer replies to the caller's message.
            reply_fn = self._recording(ask_ctx, session, session.latest_reply() or msg.reply)
            for part in outcome.messages():
                await reply_fn(part)
        except Exception:
            logger.error("!ask background task failed", exc_info=True)
        finally:
            self.service.release_session(ask_ctx, session)

    async def _route_and_answer(
        self,
        msg: MessageEvent,
        ask_ctx: AskContext,
        question: str,
        reply_target: ReplyTarget | None = None,
    ) -> None:
        try:
            status, session, decision = await self.service.route_or_begin(
                ask_ctx,
                question,
                reply_fn=msg.reply,
                reply_target=reply_target,
            )
            if status == "steered":
                if session is not None:
                    self.service.remember_session_message(ask_ctx, session, msg.id)
                await msg.send(STEERING_REPLY)
                if session is not None:
                    session.record_chat(STEERING_REPLY)
                return
            if status == "limit_reached":
                await msg.reply(STEER_LIMIT_REPLY)
                return
            if status == "session_limit_reached" or session is None:
                await msg.reply(SESSION_LIMIT_REPLY)
                return
            # A reply may have been routed with the line it replies to quoted.
            question = session.initial_question or question
            await self._answer(msg, ask_ctx, question, session, route_decision=decision)
        except Exception:
            logger.error("!ask session routing failed", exc_info=True)

    async def wait_idle(self) -> None:
        """Waits for running `!ask` answers (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    @command(name="ask")
    @parameter("question", raw=True)
    async def ask(self, ctx: CommandEvent, question: Optional[str] = None):
        """Ask the AI helper about the bot, Ravenfall, or the stream.

        Uses the knowledge base and live town/character data for fast answers.
        For missing or outdated game mechanics (or when you ask it to check the
        code), it queues a background source lookup and pings you with the result.
        Replying to one of its answers in chat works like `!ask` and continues
        that conversation, and so does replying to the `!ask` that started it.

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
        await self._start_ask(ctx.message, question, explicit=True)

    def _find_reply_target(self, ask_ctx: AskContext, msg: MessageEvent, question: str) -> ReplyTarget | None:
        """The `!ask` turn that `msg` replies to, or None.

        Looks at the message replied to (one of the caller's own `!ask` messages,
        or one of the bot's answer lines), then at the reply thread's first message.
        """
        parent_id, root_id = reply_ids(msg)
        if parent_id is not None:
            target = self.service.find_session_by_message(ask_ctx, parent_id, question)
            if target is not None:
                return target
        parent = reply_parent_of(msg)
        if parent is not None:
            target = self.service.find_replied_session(ask_ctx, parent.text, question)
            if target is not None:
                return target
        if root_id is not None and root_id != parent_id and parent_is_bot_or_author(msg):
            # A reply to another chatter inside the caller's thread isn't meant for the bot.
            return self.service.find_session_by_message(ask_ctx, root_id, question)
        return None

    async def _start_ask(self, msg: MessageEvent, question: str, *, explicit: bool) -> None:
        """Checks bans, switches and rate limits, then answers `question` in a background task.

        Args:
            msg: The chat message that asked.
            question: The question, whitespace already collapsed.
            explicit: Whether `msg` is an `!ask` command. A plain reply
                counts only when it replies to an `!ask` conversation or to one
                of the bot's `[AI]` answers.
        """
        await self._ensure_loaded()
        ask_ctx = self._context(msg)
        question = question[:MAX_QUESTION_CHARS]
        reply_parent = reply_parent_of(msg)
        reply_target = self._find_reply_target(ask_ctx, msg, question)
        if reply_target is None and not explicit and not (reply_parent is not None and reply_parent.ai_prefixed):
            # A reply to some other message.
            return
        if self.is_banned(msg.author_login, msg.author_id, chat_platform(msg)):
            await msg.reply("You can't use !ask.")
            return
        if not self.is_enabled(msg.room_id):
            await msg.reply("!ask is disabled here.")
            return
        if not self.service.configured:
            await msg.reply("AI help isn't set up yet.")
            return
        limited = self.service.check_rate_limits(ask_ctx)
        if limited is not None:
            scope, wait = limited
            key = f"{scope}:{ask_ctx.caller_user_id if scope == 'user' else ask_ctx.channel_id}"
            loop_time = asyncio.get_running_loop().time()
            if scope == "user" and self._rate_notified.get(key, 0) <= loop_time:
                self._rate_notified[key] = loop_time + wait
                await msg.reply(f"You're asking too fast. Try again in {max(1, int(wait))}s.")
            return
        if reply_parent is not None and reply_parent.ai_prefixed and reply_target is None:
            # Not one of this caller's conversations (someone else's answer, or one
            # too old to find): show the model the message being replied to.
            question = quote_reply(reply_parent.text, question)
        clean_q = question
        ask_ctx = await self._with_player(msg, ask_ctx)
        session = None
        if reply_target is None:
            session = self.service.try_open_if_idle(ask_ctx, clean_q, reply_fn=msg.reply)
        if session is not None:
            task = asyncio.create_task(self._answer(msg, ask_ctx, clean_q, session))
        else:
            task = asyncio.create_task(self._route_and_answer(msg, ask_ctx, clean_q, reply_target))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @on_message(lambda e: reply_ids(e)[0] is not None)
    async def reply_follow_up(self, ctx: MessageEvent, _result: bool):
        """A reply to an `!ask` conversation, handled like `!ask`."""
        if not self.service.settings.ai_help_enabled:
            return
        if str(ctx.author_id) == str(ctx.bot_user_id):
            return
        text = " ".join((ctx.text or "").split())
        if _COMMAND_RE.match(text):
            # A command sent as a reply; `!ask` looks up the reply itself.
            return
        kick = kick_reply(ctx)
        question = reply_question(
            text, kick.username if kick is not None else getattr(ctx.data, "reply_parent_user_login", None),
        )
        if question is None:
            return
        await self._start_ask(ctx, question, explicit=False)

    # Moderator commands

    @command(name="aion", aliases=["aienable"])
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

    @command(name="aion global", aliases=["aion all", "aienable global", "aienable all"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aion_global(self, ctx: CommandEvent):
        """Enable !ask globally and clear per-town overrides."""
        await self._set_switch(ctx, None, True)

    @command(name="aioff", aliases=["aidisable"])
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

    @command(name="aioff global", aliases=["aioff all", "aidisable global", "aidisable all"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aioff_global(self, ctx: CommandEvent):
        """Disable !ask globally and clear per-town overrides."""
        await self._set_switch(ctx, None, False)

    @command(name="aiban")
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aiban(self, ctx: CommandEvent, user: str):
        """Ban a user from using !ask.

        Matches by both user ID (when resolvable) and username, and
        persists across restarts.

        Args:
            user: Username to ban, or kick:name or twitch:name (with or without leading @).
        """
        found = await self._find_user(ctx.message, user)
        if found is None:
            return
        await self.global_context.command_bans.ban(
            found.login, found.user_id, [BAN_TARGET], added_by=ctx.message.author_login, platform=found.platform,
        )
        await ctx.message.reply(f"{found.name} can no longer use !ask.")

    @command(name="aiunban")
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aiunban(self, ctx: CommandEvent, user: str):
        """Remove a user from the !ask ban list.

        Args:
            user: Username to unban, or kick:name or twitch:name (with or without leading @).
        """
        found = await self._find_user(ctx.message, user)
        if found is None:
            return
        removed = await self.global_context.command_bans.unban(
            found.login, found.user_id, [BAN_TARGET], by=ctx.message.author_login, platform=found.platform,
        )
        if self.is_banned(found.login, found.user_id, found.platform):
            await ctx.message.reply(f"{found.name} is banned from every command. An admin can lift that with !cmdunban.")
            return
        if not removed:
            await ctx.message.reply(f"{found.name} was not banned from !ask.")
            return
        await ctx.message.reply(f"{found.name} can use !ask again.")

    @command(name="aibanlist", aliases=["aibanned"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aibanlist(self, ctx: CommandEvent):
        """Show all users banned from !ask (uploads a paste link if the list is long)."""
        names = self.global_context.command_bans.logins_banned_from(BAN_TARGET)
        if not names:
            await ctx.message.reply("No one is banned from !ask.")
            return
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

        Updates Ravenfall-Legacy to the latest release tag, RavenBot to its
        commit from that release's date, and fast-forwards RavenNest, then marks
        affected knowledge base notes stale.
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
        here = "enabled" if self.is_enabled(ctx.message.room_id) else "disabled"
        everywhere = "enabled" if self._global_enabled else "disabled"
        parts = [f"!ask {here} here (global {everywhere})"]
        if not status["configured"]:
            parts.append("not configured: " + ", ".join(status["missing"]))
        versions = [
            f"{name} {v.get('ref') or ''} {(v.get('sha') or '')[:7]}".replace("  ", " ").strip()
            for name, v in status["versions"].items() if v.get("sha")
        ]
        sessions = status.get("sessions") or {}
        here_count = sessions.get(str(ctx.message.room_id), 0)
        parts.append(f"conversations {sum(sessions.values())} active ({here_count} here)")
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
        parts.append("prometheus on" if status.get("prometheus") else "prometheus off")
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
        cooldowns = status.get("cooldowns") or {}
        if cooldowns:
            parts.append("quota cooldown " + ", ".join(f"{name} {secs}s" for name, secs in cooldowns.items()))
        elif status["cooldown_s"]:
            parts.append(f"quota cooldown {status['cooldown_s']}s")
        models = status.get("models") or {}
        if models:
            parts.append("speed " + ", ".join(_format_model_health(name, h) for name, h in models.items()))
        await ctx.message.reply(" | ".join(parts))

    # Trusted users, memories and audits

    @command(name="aitrust")
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aitrust(self, ctx: CommandEvent, user: str):
        """Allow a user to add, edit, or delete AI help stream memories.

        Moderators, broadcasters, and bot admins are already trusted automatically.

        Args:
            user: Username to trust, or kick:name or twitch:name (with or without leading @).
        """
        found = await self._find_user(ctx.message, user)
        if found is None:
            return
        if found.platform == KICK and found.user_id is None:
            # On Kick only the id counts: names can be given up and taken by others
            await ctx.message.reply(f"I haven't seen a {found.name} yet.")
            return
        await self._ensure_loaded()
        key, user_id = _trust_key(found), found.user_id
        async with get_async_session() as session:
            await trust_ai_help_user(session, key, user_id, ctx.message.author_login)
        self._trusted[key] = user_id
        logger.info(f"!ask trusted {key} (id {user_id}) (by {ctx.message.author_login})")
        await ctx.message.reply(f"{found.name} is now trusted to manage bot memories.")

    @command(name="aiuntrust")
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def aiuntrust(self, ctx: CommandEvent, user: str):
        """Remove a user from the AI help trusted list.

        Args:
            user: Username to remove, or kick:name or twitch:name (with or without leading @).
        """
        found = await self._find_user(ctx.message, user)
        if found is None:
            return
        await self._ensure_loaded()
        key = _trust_key(found)
        async with get_async_session() as session:
            removed = await untrust_ai_help_user(session, key)
        __ = self._trusted.pop(key, None)
        if not removed:
            await ctx.message.reply(f"{found.name} was not on the trusted list.")
            return
        logger.info(f"!ask untrusted {key} (by {ctx.message.author_login})")
        await ctx.message.reply(f"{found.name} is no longer on the trusted list.")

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
        if not self.is_trusted(msg.author_login, msg.author_id, msg.author_roles, chat_platform(msg)):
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
        page_scope = GLOBAL_SCOPE if scope_norm in ("global", "g") else str(msg.room_id)
        try:
            url = await self.service.memory_page_link(page_scope, msg.room_name)
        except Exception:
            logger.exception("Couldn't write the AI help memories page")
            url = None
        if url is not None:
            # The page has them all, kept current; chat gets the start of the list.
            room = BANLIST_INLINE_CHARS - len(url)
            shown = inline if len(inline) <= room else _cut_items(summary_items, room) + "…"
            await msg.reply(f"Memories ({len(entries)}): {shown} {url}")
            return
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
        if not self.is_trusted(msg.author_login, msg.author_id, msg.author_roles, chat_platform(msg)):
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

    # Personal preferences

    @staticmethod
    def _is_mod(msg: MessageEvent) -> bool:
        return _highest_role(msg.author_roles).level() >= UserRole.MODERATOR.level()

    async def _pref_target(self, msg: MessageEvent, user: str | None) -> tuple[str | None, str, bool] | None:
        """Whose preferences a command acts on: `(owner key, login, own)`.

        Replies and returns None when `user` isn't a username or the caller can't
        act on someone else's (moderators+ only).
        """
        own_login = msg.author_login.lower()
        if not user:
            return pref_owner(msg.author_id, own_login), own_login, True
        if user.lstrip("@").lower() == own_login:
            return pref_owner(msg.author_id, own_login), own_login, True
        if ":" not in user and not TWITCH_LOGIN_RE.match(user.lstrip("@").lower()) and chat_platform(msg) == TWITCH:
            await msg.reply(f"'{user}' is not a Twitch username.")
            return None
        if not self._is_mod(msg):
            await msg.reply("Only moderators can manage other users' preferences.")
            return None
        found = await self._find_user(msg, user)
        if found is None:
            return None
        if found.platform == KICK:
            return found.user_id, found.name, False  # one of a Kick user is never saved by name
        owner = await self.service.user_prefs.resolve_user_id(found.user_id, found.login)
        return owner, found.name, False

    @command(name="aiprefs", aliases=["aipreferences", "aipref"])
    @cooldown(1, 5, BucketType.USER)
    async def aiprefs(self, ctx: CommandEvent, user: Optional[str] = None):
        """Show the personal preferences !ask remembers about you (pronouns, timezone, main character, reply style...).

        Save one by telling !ask, e.g. `!ask remember my pronouns are they/them`; remove one with `!aiforgetpref`.

        Args:
            user: Moderators: show another user's preferences.
        """
        msg = ctx.message
        if not await self._history_checks(msg):
            return
        if user and not self._is_mod(msg) and user.lstrip("@").lower() != msg.author_login.lower():
            await msg.reply("Only moderators can inspect other users' preferences.")
            return
        target = await self._pref_target(msg, user)
        if target is None:
            return
        owner, login, own = target
        entries = await self.service.user_prefs.list_for_user(owner) if owner else []
        if not entries:
            if own:
                await msg.reply(
                    "You have no saved preferences. Tell me in !ask "
                    '(e.g. "!ask remember my pronouns are they/them") to save one.'
                )
            else:
                await msg.reply(f"{login} has no saved preferences.")
            return
        head = f"Your preferences ({len(entries)}): " if own else f"{login}'s preferences ({len(entries)}): "
        items = [f"#{e.id} {e.key}: {e.value}" for e in entries]
        inline = "; ".join(items)
        if len(head) + len(inline) <= BANLIST_INLINE_CHARS:
            await msg.reply(head + inline)
            return
        detail = [f"# !ask preferences of {login}", ""] + [f"- **#{e.id} {e.key}**: {e.value}" for e in entries]
        try:
            url = await upload_to_bin("\n".join(detail), markdown=True, title=f"Preferences: {login}")
        except Exception:
            logger.exception("Couldn't upload !aiprefs")
            url = None
        room = BANLIST_INLINE_CHARS - len(head) - (len(url) + 1 if url else 0)
        await msg.reply(head + _cut_items(items, room) + "…" + (f" {url}" if url else ""))

    @command(name="aiforgetpref", aliases=["aiclearprefs"])
    @parameter("target", raw=True)
    @cooldown(1, 5, BucketType.USER)
    async def aiforgetpref(self, ctx: CommandEvent, target: Optional[str] = None):
        """Delete one of your saved !ask preferences by #id or key, or `all` of them.

        Examples: `!aiforgetpref #3`, `!aiforgetpref timezone`, `!aiforgetpref all`.
        Moderators can name a user first: `!aiforgetpref @user all`.

        Args:
            target: `#id`, a key, or `all`; moderators may start with `@user`.
        """
        msg = ctx.message
        if not await self._history_checks(msg):
            return
        words = str(target or "").split()
        user: str | None = None
        if words and words[0].startswith("@"):
            user = words.pop(0)
        what = " ".join(words)
        if not what:
            await msg.reply("Say which preference to forget: !aiforgetpref #id, !aiforgetpref <key>, or !aiforgetpref all.")
            return
        resolved = await self._pref_target(msg, user)
        if resolved is None:
            return
        owner, login, own = resolved
        whose = "your" if own else f"{login}'s"
        store = self.service.user_prefs
        if owner is None:
            await msg.reply("No saved preferences to forget.")
            return
        if what.lower() == "all":
            count = await store.clear(owner)
            logger.info(f"!aiforgetpref all for {login} ({count}) (by {msg.author_login})")
            if count:
                await msg.reply(f"Forgot all {count} of {whose} saved preferences.")
            else:
                await msg.reply("You have no saved preferences." if own else f"{login} has no saved preferences.")
            return
        id_text = what.lstrip("#")
        try:
            if id_text.isdigit():
                entry = await store.delete(owner, pref_id=int(id_text))
                label = f"#{id_text}"
            else:
                entry = await store.delete(owner, key=what)
                label = f"'{what}'"
        except UserPrefError as exc:
            await msg.reply(str(exc))
            return
        if entry is None:
            await msg.reply(f"No saved preference {label} in {whose} preferences.")
            return
        logger.info(f"!aiforgetpref #{entry.id} {entry.key!r} for {login} (by {msg.author_login})")
        await msg.reply(f"Forgot {whose} preference #{entry.id} {entry.key}.")

    @command(name="aiaudit")
    @parameter("topic", raw=True)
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
        if not self.is_trusted(msg.author_login, msg.author_id, msg.author_roles, chat_platform(msg)):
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
            job = self.service.research_queue.get_job(ticket.job_id) if self.service.research_queue else None
            ack = "Auditing my notes against the code now. I'll reply when I've checked it." + sessions_hint(
                job.session_id if job is not None else None,
            )
            await msg.reply(ack)
            self.service.record_job_chat(ticket.job_id, ack)
        elif ticket.status == "already_in_progress":
            await msg.reply("Already auditing that topic — I'll ping you when it's done.")
        elif ticket.status == "budget_exhausted":
            await msg.reply("Code-check budget is used up for now. Try again later.")
        elif ticket.status == "busy":
            await msg.reply("The code-check queue is full right now. Try again in a minute.")
        else:
            await msg.reply("Code auditing isn't available right now.")

    # Conversation history

    async def _upload_transcript(self, title: str, markdown: str) -> str | None:
        return await upload_to_bin(markdown, markdown=True, title=title)

    async def _history_checks(self, msg: MessageEvent) -> bool:
        """The `!ask` switches and bans, for the history commands. Replies and returns False when they fail."""
        if not self.service.settings.ai_help_enabled:
            await msg.reply("AI help isn't turned on for this bot.")
            return False
        await self._ensure_loaded()
        if self.is_banned(msg.author_login, msg.author_id, chat_platform(msg)):
            await msg.reply("You can't use !ask.")
            return False
        if not self.is_enabled(msg.room_id):
            await msg.reply("!ask is disabled here.")
            return False
        return True

    async def _history_scope(self, msg: MessageEvent, user: str | None, all_: bool) -> Scope:
        """Whose conversations to show, in every channel: the caller's own, one user's or everyone's.

        Conversations are public (they happened in chat), so anyone can look at anyone's.
        """
        if user:
            login = user.lstrip("@").lower()
            if login == msg.author_login.lower():
                return Scope(user_id=str(msg.author_id) if msg.author_id else None, login=login)
            try:
                found = await find_user(
                    self.global_context, user, prefer=chat_platform(msg), twitch_lookup=self._lookup_twitch_id,
                )
            except CommandError:
                return Scope(user_id=None, login=login)
            return Scope(user_id=found.user_id, login=found.login)
        if all_:
            return Scope()
        return Scope(user_id=str(msg.author_id) if msg.author_id else None, login=msg.author_login)

    def _history_link(self, scope: Scope, start: float, search: str | None) -> str | None:
        """The `!aisessions` page on the site for this filter, or None without the site (or on an error)."""
        try:
            return self.service.history_link(
                user_id=scope.user_id, login=scope.login, start=start, search=search or "",
            )
        except Exception:
            logger.exception("Couldn't save an !aisessions page")
            return None

    async def _paste_url(self, title: str, markdown: str) -> str | None:
        try:
            return await self._pastes.url(title, markdown)
        except Exception:
            logger.exception("Couldn't upload an !ask transcript")
            return None

    @staticmethod
    def _whose(scope: Scope, msg: MessageEvent) -> tuple[bool, str]:
        """Whether `scope` is the viewer's own conversations, and how to name them in chat."""
        if scope.everyone:
            return False, "all !ask conversations"
        # The same name on Twitch and Kick can be two people
        if (scope.login or "").lower() == msg.author_login.lower() and (
            not scope.user_id or str(scope.user_id) == str(msg.author_id)
        ):
            return True, "your !ask conversations"
        return False, f"{scope.login}'s !ask conversations"

    @staticmethod
    def _no_conversations(scope: Scope, own: bool, what: str) -> str:
        """`You have no !ask {what}`, `{login} has no !ask {what}` or `No !ask {what}`."""
        if scope.everyone:
            return f"No !ask {what}"
        if own:
            return f"You have no !ask {what}"
        return f"{scope.login} has no !ask {what}"

    @command(name="aisessions", aliases=["aihistory"])
    @parameter("user", converter=AccountName)
    @parameter("all_", display_name="all", aliases=["all", "a"])
    @parameter("since", aliases=["since", "last"])
    @parameter("search", aliases=["search", "s"])
    @cooldown(1, 10, BucketType.USER)
    async def aisessions(
        self,
        ctx: CommandEvent,
        user: Optional[str] = None,
        *,
        all_: bool = False,
        since: Optional[str] = None,
        search: Optional[str] = None,
    ):
        """Show your !ask conversations: what's running now, and a live page of the last day.

        Lists every message chat saw and the steps the bot took in between. Use `!aisession`
        to open one conversation.

        Args:
            user: View another user's conversations.
            all_: View everyone's conversations.
            since: Lookback window (default 1 day, max 7 days), e.g. `--since=12h`, `--since=3d`, `--since=2d12h`. A bare number is days.
            search: Only include conversations containing this text, e.g. `--search=sailing`.
        """
        msg = ctx.message
        if not await self._history_checks(msg):
            return
        scope = await self._history_scope(msg, user, all_)
        since_r = parse_since(since)
        if since_r.error:
            await msg.reply(since_r.error)
            return
        files = await self.service.chat_transcripts.load()
        live = self.service.live_state()
        now = time.time()
        convs = build_conversations(files, live)
        chosen = select(convs, scope, since_s=since_r.seconds, now=now, search=search)
        queued = queued_standalone(live, scope, convs) if not (search or "").strip() else []
        own, whose = self._whose(scope, msg)
        range_label = last_range_text(since_r.seconds)
        if not chosen and not queued:
            found = " matching that" if (search or "").strip() else ""
            await msg.reply(self._no_conversations(scope, own, f"conversations{found} in the {range_label} (UTC)."))
            return
        estimate = research_estimate(files, now)
        items: list[RunningItem] = []
        for conv in (c for c in chosen if c.running):
            who = "" if own else f"{conv.owner} "
            question = next((line.text for line in conv.lines if line.role == "question"), "")
            items.append(RunningItem(
                f"{clock(conv.start)} {who}", question, conversation_status(conv, now, estimate), live_link(conv.key),
            ))
        for job in queued:
            # A standalone `!aiaudit` waiting in line: its own session id is its conversation.
            items.append(RunningItem("", job.label, job_status(job, now, estimate), live_link(job.session_id)))
        if chosen:
            url = self._history_link(scope, now - since_r.seconds, search)
            if url is None:
                title, markdown = render_paste(
                    chosen, since=since_r, now=now,
                    label=scope_label(scope, msg.author_login), search=search,
                )
                url = await self._paste_url(title, markdown) or "couldn't upload the transcript"
            capped = ", 7 days max" if since_r.clamped else ""
            tail = f"{whose}, {range_label} (UTC{capped}): {url}"
        else:
            tail = f"nothing else in the {range_label}"
        room = SESSIONS_LINE_BUDGET - utf16_len(tail) - 3
        running = running_line(items, room, clean=lambda text: sanitize(text, SESSIONS_LINE_BUDGET)) if items else None
        if running:
            await msg.reply(f"{running} · {tail}")
        else:
            # "Your ..." and "All ...", but a login keeps its case.
            await msg.reply(tail[:1].upper() + tail[1:] if own or scope.everyone else tail)

    @command(name="aisession", aliases=["airead"])
    @parameter("when", greedy=True)
    @parameter("all_", display_name="all", aliases=["all", "a"])
    @cooldown(1, 10, BucketType.USER)
    async def aisession(self, ctx: CommandEvent, when: Optional[str] = None, *, all_: bool = False):
        """Open one !ask conversation by its UTC start time (defaults to your latest).

        Args:
            when: Start time in UTC (`14:32`, `14:32:05`, `Dec 6 22:41`, `12-06 22:41`) or `last` (default). Add `@user` for someone else's.
            all_: Search across everyone's conversations.
        """
        msg = ctx.message
        if not await self._history_checks(msg):
            return
        words = str(when or "").split()
        users = [w for w in words if w.startswith("@") and len(w) > 1]
        query = parse_when(" ".join(w for w in words if w not in users) or "last")
        if query is None or len(users) > 1:
            await msg.reply("Provide a UTC start time like !aisession 14:32 or !aisession Dec 6 22:41, or omit it for your latest conversation.")
            return
        scope = await self._history_scope(msg, users[0] if users else None, all_)
        files = await self.service.chat_transcripts.load()
        now = time.time()
        convs = select(build_conversations(files, self.service.live_state()), scope, since_s=MAX_LOOKBACK_S, now=now)
        hits = find_by_time(convs, query)
        own, _whose = self._whose(scope, msg)
        if not hits:
            if query.last:
                await msg.reply(self._no_conversations(scope, own, "conversations in the last 7 days."))
            else:
                await msg.reply(self._no_conversations(
                    scope, own, f"conversation from {query.text()} UTC in the last 7 days.",
                ))
            return
        if len(hits) > 1:
            listed = ", ".join(clock(c.start, seconds=True) + ("" if own else f" {c.owner}") for c in hits[:8])
            more = "Add the seconds" + ("" if own else " or @user")
            await msg.reply(f"{len(hits)} conversations started at that time: {listed}. {more}.")
            return
        conv = hits[0]
        # The conversation's own page on the site, which follows it while it runs; a paste without the site.
        url = live_link(conv.key)
        if url is None:
            title, markdown = render_single(conv, now)
            url = await self._paste_url(title, markdown) or "couldn't upload the transcript"
        head = f"{day_label(conv.start)} {clock(conv.start)} UTC · {conv.owner}"
        suffix = f" · {'Live: ' if conv.running else ''}{url}"
        if conv.running:
            body = f"{head} · {conversation_status(conv, now, research_estimate(files, now))}"
        else:
            body = f"{head} · {span_text(conv.last - conv.start)} · {conv.outcome}"
            reply = conv.last_bot_line()
            if reply:
                body += f": {reply}"
        await msg.reply(sanitize(body, SESSIONS_LINE_BUDGET - utf16_len(suffix)) + suffix)
