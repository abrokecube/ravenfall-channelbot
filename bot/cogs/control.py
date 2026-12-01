"""!control cog: lets chatters run allowlisted Ravenfall commands on the streamer's characters.

Translates chat text through `bot/gamecommands/` and sends the game message directly
through the middleman (`bot/gameio.py:send_ravenfall`) with a safe sender
(`get_sender_str(..., safe=True)`). Never posts chat through multichat.

The on/off switch is saved in the database; with nothing saved it is off everywhere.
"""

import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, timezone
import logging
import re

from twitchAPI.helper import first

from bot.commands.checks import MinPermissionLevel
from bot.commands.cog import Cog
from bot.commands.converters import RFChannelConverter
from bot.commands.decorators import checks, command, parameter
from bot.commands.enums import UserRole
from bot.commands.events import CommandEvent
from bot.config import get_settings
from bot.gamecommands import CommandRefused, TranslateContext, translate
from bot.gamecommands.parsers import player_name
from bot.gameio import (
    CouldNotSendMessageError,
    GameTimeoutError,
    get_sender_str,
    send_ravenfall,
)
from bot.gifting import gift_lock
from bot.message_builders import RavenBotMessageBuilder
from bot.multichat_command import get_char_info
from bot.ravenfallchannel import RFChannel
from database.session import get_async_session
from utils.utils import upload_to_bin
from database.utils import (
    CONTROL_SWITCH_GLOBAL,
    ban_control_user,
    block_control_character,
    load_control_banned_users,
    unban_control_user,
    load_control_blocked_characters,
    unblock_control_character,
    clear_town_control_switches,
    get_channel_sender_map,
    load_control_switches,
    record_control_log,
    save_control_switch,
)

logger = logging.getLogger(__name__)

# Identifiers that move items or coins and must serialize with the credit system's gifts.
GIFT_IDENTIFIERS = frozenset(("gift_item", "send_item"))

# Visual-only handlers (ObservePlayer.cs, PlayerScale.cs) do not send a reply on success.
SILENT_IDENTIFIERS = frozenset(("observe", "set_player_scale"))
DEFAULT_COMMAND_TIMEOUT = 15
SILENT_COMMAND_TIMEOUT = 2

# How many names `!control list` shows in chat before the paste link.
LIST_SHOWN = 5

TWITCH_LOGIN_RE = re.compile(r"^[a-z0-9_]{1,25}$")

ELEVATED_SENDER_FLAGS = (
    "IsBroadcaster",
    "IsModerator",
    "IsGameAdministrator",
    "IsGameModerator",
)


async def get_owner_char_entries() -> list[dict] | None:
    """The streamer's characters from multichat's `get_char_info()`, or None on failure.

    Each entry has `user_name`, `index` (the character number, 1-based) and the
    `channel_id` of the town it's in. Only well-formed entries are kept.
    """
    try:
        resp = await get_char_info()
    except Exception:
        logger.warning("Failed to fetch owner characters from multichat", exc_info=True)
        return None
    if not isinstance(resp, dict) or resp.get("status") != 200 or not isinstance(resp.get("data"), list):
        logger.warning(f"Multichat get_char_info returned unexpected response: {resp!r}")
        return None
    return [
        entry for entry in resp["data"]
        if isinstance(entry, dict)
        and isinstance(entry.get("user_name"), str)
        and entry["user_name"].strip()
    ]


async def get_owner_characters(entries: list[dict] | None = None) -> set[str] | None:
    """Return lowercase logins of the streamer's own characters, or None on failure.

    Uses multichat's `get_char_info()` (the same character registry used by
    `restockscrolls` and `countloyaltypoints`) plus `OWNER_TWITCH_USERNAME` from
    settings. Fails closed (returns None) if multichat does not return HTTP 200.
    Pass `entries` from `get_owner_char_entries()` to avoid fetching them again.
    """
    if entries is None:
        entries = await get_owner_char_entries()
    if entries is None:
        return None

    owners = {entry["user_name"].strip().lower() for entry in entries}
    owner_login = (get_settings().owner_twitch_username or "").strip().lower()
    if owner_login:
        owners.add(owner_login)
    return owners


class ControlCog(Cog):
    """Cog for `!control <character> !<game command ...>` and its admin kill switch."""

    help_doc = """
    Run allowlisted Ravenfall game commands on the streamer's own characters in a town: `!control <character> !<game command ...>` (add `-c <town>` to target another town).

    **Finding Characters**

    - Use `!control list` (alias `!controllable`) to see which streamer characters are currently in the town and available (shown with their `#1`–`#3` character slot).

    **Allowed vs. Restricted Commands**

    - **Allowed:** movement & training (`!train`, `!sail`, `!travel`, `!ferry`, `!onsen`, `!teleport`), gathering & crafting (`!craft`, `!brew`, `!cook`, `!gather`, `!mine`, `!farm`, `!chop`, `!fish`), gear & looks (`!equip`, `!unequip`, `!outfit`, `!toggle`, `!diaper`, `!pet`, `!title`, `!loadout`, `!big`, `!small`, `!show`), items (`!use`, `!enchant`, `!disenchant`, `!count`, `!value`, `!req`, `!usage`, `!examine`, and `!gift`/`!send` to other streamer characters only), events & tavern games (`!dungeon`, `!raid`, `!arena`, `!hero`, `!ravebridge`, `!tower`, `!boat`, `!duel`, `!quest`, `!exp`, `!tictactoe`, `!race`, `!dig`, `!banana`, `!regatta`), plus `!claim`, `!redeem`, `!shop`, and `!weather`.
    - **Blocked:** streamer/mod-only, destructive, and economy-risk commands (`!marketplace`, `!sell`, `!buy`, `!vendor`, `!clan`, `!join`, `!leave`, `!auto`, `!village`, `!kick`, `!appearance`, `!raidwar`, `!pirates`, etc.). All controlled commands run without streamer/mod game permissions.

    **Limits & Moderation**

    - Each character runs one controlled command at a time; item transfers serialize with the credit system's stock gifts.
    - Admins can enable/disable `!control` per town or globally (`!control status`), block specific characters, or ban users. All attempts are logged.

    **Examples**

    ```text
    !control list
    !control stock0 !train fishing 90
    !control stock0 !craft rune sword 5
    ```
    """

    def __init__(self, event_manager):
        super().__init__(event_manager)
        self._character_locks: dict[str, asyncio.Lock] = {}
        # Kill switch: saved in control_switches and loaded on first use. With no
        # saved rows (a fresh deploy) it is off everywhere.
        self._global_enabled: bool = False
        self._town_enabled: dict[str, bool] = {}
        # Characters !control may not drive, from control_blocked_characters.
        # Loaded with the switches: until both load, !control stays off.
        self._blocked: set[str] = set()
        # Users banned from !control, {login: user id or None}, from control_banned_users.
        self._banned: dict[str, str | None] = {}
        self._switches_loaded = False
        self._switches_lock = asyncio.Lock()

    def _character_lock(self, character: str) -> asyncio.Lock:
        key = character.lower()
        lock = self._character_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._character_locks[key] = lock
        return lock

    async def _ensure_switches_loaded(self) -> None:
        """Load the saved switches once. On a database error stay off and retry next time."""
        if self._switches_loaded:
            return
        async with self._switches_lock:
            if self._switches_loaded:
                return
            try:
                async with get_async_session() as session:
                    saved = await load_control_switches(session)
                    blocked = await load_control_blocked_characters(session)
                    banned = await load_control_banned_users(session)
            except Exception:
                logger.error("Failed to load !control switches; treating !control as off", exc_info=True)
                return
            self._global_enabled = saved.pop(CONTROL_SWITCH_GLOBAL, False)
            self._town_enabled = saved
            self._blocked = blocked
            self._banned = banned
            self._switches_loaded = True

    def is_banned(self, user_login: str, user_id: str | int | None) -> bool:
        """Whether this Twitch user is banned from !control, by id or by login."""
        if user_login and user_login.lower() in self._banned:
            return True
        return user_id is not None and str(user_id) in {i for i in self._banned.values() if i}

    async def _lookup_twitch_id(self, login: str) -> str | None:
        """The Twitch user id for `login`, or None if it can't be looked up."""
        try:
            twitch = self.global_context.ravenfall_manager.chat.twitch
            user = await first(twitch.get_users(logins=[login]))
        except Exception:
            logger.warning(f"Could not look up the Twitch id of {login}", exc_info=True)
            return None
        return str(user.id) if user is not None else None

    def is_blocked(self, character: str) -> bool:
        """Whether `character` is on the !control blacklist."""
        return character.lower() in self._blocked

    def is_enabled(self, channel_id: str | int) -> bool:
        """Whether `!control` is currently enabled in `channel_id`."""
        cid = str(channel_id)
        if cid in self._town_enabled:
            return self._town_enabled[cid]
        return self._global_enabled

    async def set_global_enabled(self, enabled: bool) -> None:
        """Turn `!control` on or off globally, clearing per-town overrides, and save it."""
        await self._ensure_switches_loaded()
        async with get_async_session() as session:
            await clear_town_control_switches(session)
            await save_control_switch(session, CONTROL_SWITCH_GLOBAL, enabled)
        self._global_enabled = enabled
        self._town_enabled.clear()

    async def set_town_enabled(self, channel_id: str | int, enabled: bool) -> None:
        """Turn `!control` on or off for one town, and save it."""
        await self._ensure_switches_loaded()
        async with get_async_session() as session:
            await save_control_switch(session, channel_id, enabled)
        self._town_enabled[str(channel_id)] = enabled

    async def _log_attempt(
        self,
        *,
        channel: RFChannel,
        ctx: CommandEvent,
        character: str,
        raw_text: str,
        allowed: bool,
        identifier: str | None = None,
        content=None,
        sender_name: str | None = None,
        refusal_reason: str | None = None,
    ) -> None:
        try:
            async with get_async_session() as session:
                await record_control_log(
                    session,
                    channel_id=channel.channel_id,
                    channel_name=channel.channel_name,
                    user_id=ctx.message.author_id,
                    user_login=ctx.message.author_login,
                    character=character,
                    raw_text=raw_text,
                    allowed=allowed,
                    identifier=identifier,
                    content=content,
                    sender_name=sender_name,
                    refusal_reason=refusal_reason,
                )
        except Exception:
            logger.error("Failed to record !control log entry", exc_info=True)

    async def _refuse(
        self,
        ctx: CommandEvent,
        channel: RFChannel,
        character: str,
        raw_text: str,
        reason: str,
    ) -> None:
        await self._log_attempt(
            channel=channel,
            ctx=ctx,
            character=character,
            raw_text=raw_text,
            allowed=False,
            refusal_reason=reason,
        )
        await ctx.message.reply(reason)

    async def _apply_switch(
        self,
        ctx: CommandEvent,
        *,
        channel: RFChannel | None,
        all_: bool,
        enabled: bool,
    ) -> None:
        state_word = "enabled" if enabled else "disabled"
        if all_ or channel is None:
            await self.set_global_enabled(enabled)
            logger.info(f"!control {state_word} globally by {ctx.message.author_login}")
            await ctx.message.reply(f"!control is now {state_word} globally.")
            return
        await self.set_town_enabled(channel.channel_id, enabled)
        logger.info(f"!control {state_word} for {channel.channel_name} by {ctx.message.author_login}")
        await ctx.message.reply(f"!control is now {state_word} for {channel.channel_name}.")

    @command(
        name="control enable",
        aliases=["control on", "controlenable"],
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("all_", display_name="all", aliases=["a", "global", "g"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_enable(
        self,
        ctx: CommandEvent,
        *,
        channel: RFChannel = "this",
        all_: bool = False,
    ):
        """Enable !control for a town or globally across all towns.

        Args:
            channel: Target Ravenfall channel.
            all_: Enable !control globally and clear per-town overrides.
        """
        await self._apply_switch(ctx, channel=channel, all_=all_, enabled=True)

    @command(
        name="control enable all",
        aliases=["control on all", "control enable global", "control on global"],
    )
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_enable_all(self, ctx: CommandEvent):
        """Enable !control globally across all towns."""
        await self._apply_switch(ctx, channel=None, all_=True, enabled=True)

    @command(
        name="control disable",
        aliases=["control off", "controldisable", "control kill"],
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("all_", display_name="all", aliases=["a", "global", "g"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_disable(
        self,
        ctx: CommandEvent,
        *,
        channel: RFChannel = "this",
        all_: bool = False,
    ):
        """Disable !control for a town or globally across all towns.

        Args:
            channel: Target Ravenfall channel.
            all_: Disable !control globally and clear per-town overrides.
        """
        await self._apply_switch(ctx, channel=channel, all_=all_, enabled=False)

    @command(
        name="control disable all",
        aliases=[
            "control off all",
            "control disable global",
            "control off global",
            "control kill all",
        ],
    )
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_disable_all(self, ctx: CommandEvent):
        """Disable !control globally across all towns."""
        await self._apply_switch(ctx, channel=None, all_=True, enabled=False)

    @command(
        name="control status",
        aliases=["controlstatus"],
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_status(self, ctx: CommandEvent, *, channel: RFChannel = "this"):
        """Report whether !control is enabled in a town and globally.

        Args:
            channel: Target Ravenfall channel.
        """
        await self._ensure_switches_loaded()
        town_state = "enabled" if self.is_enabled(channel.channel_id) else "disabled"
        global_state = "enabled" if self._global_enabled else "disabled"
        await ctx.message.reply(
            f"!control is {town_state} for {channel.channel_name} (global: {global_state})."
        )

    @command(name="control list", aliases=["control who", "controllable"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def control_list(self, ctx: CommandEvent, *, channel: RFChannel = "this"):
        """List the streamer's characters that !control can drive in a town.

        Excludes blocked characters and notes when !control is currently disabled.

        Args:
            channel: Target Ravenfall channel.
        """
        await self._ensure_switches_loaded()
        entries = await get_owner_char_entries()
        owner_characters = await get_owner_characters(entries) if entries is not None else None
        try:
            players = await channel.get_players()
        except Exception:
            logger.warning(f"Failed to query players for {channel.channel_name}", exc_info=True)
            players = None
        if owner_characters is None or players is None:
            await ctx.message.reply("Could not check the streamer's characters right now.")
            return

        in_town = {
            p["name"].strip().lower()
            for p in players
            if isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"].strip()
        }
        # The character number of each account's character in this town.
        numbers = {
            entry["user_name"].strip().lower(): entry["index"]
            for entry in entries
            if str(entry.get("channel_id")) == str(channel.channel_id)
            and isinstance(entry.get("index"), int)
        }
        names = [
            f"{name} #{numbers[name]}" if name in numbers else name
            for name in sorted((owner_characters & in_town) - self._blocked)
        ]
        off = "" if self.is_enabled(channel.channel_id) else " (!control is off here)"
        if not names:
            await ctx.message.reply(f"No characters can be controlled in {channel.channel_name}.{off}")
            return
        await ctx.message.reply(await self._shorten_names(channel, names) + off)

    async def _shorten_names(self, channel: RFChannel, names: list[str]) -> str:
        """A few names and a paste link to the rest, like !uses and !loot."""
        count = f"{len(names)} controllable"
        if len(names) <= LIST_SHOWN:
            return f"{count}: {', '.join(names)}"
        paste = [
            f"Characters !control can drive in {channel.channel_name} "
            f"({len(names)}, {datetime.now(timezone.utc).strftime('%d %B %Y %H:%M:%S UTC')}):",
            "",
            *names,
        ]
        try:
            paste_url = await upload_to_bin("\n".join(paste))
        except Exception:
            logger.exception("Couldn't upload the !control character list")
            paste_url = None
        shown = f"{count}: {', '.join(names[:LIST_SHOWN])} and {len(names) - LIST_SHOWN} more"
        return f"{shown} ✦ {paste_url}" if paste_url else shown

    @command(name="control ban")
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_ban(self, ctx: CommandEvent, user: str):
        """Ban a Twitch user from running !control commands.

        Args:
            user: Twitch username to ban from !control.
        """
        login = user.lstrip("@").lower()
        if not TWITCH_LOGIN_RE.match(login):
            await ctx.message.reply(f"'{user}' is not a Twitch username.")
            return
        await self._ensure_switches_loaded()
        user_id = await self._lookup_twitch_id(login)
        async with get_async_session() as session:
            await ban_control_user(session, login, user_id, ctx.message.author_login)
        self._banned[login] = user_id
        logger.info(f"!control banned {login} (id {user_id}) (by {ctx.message.author_login})")
        await ctx.message.reply(f"{login} can no longer use !control.")

    @command(name="control unban")
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_unban(self, ctx: CommandEvent, user: str):
        """Unban a Twitch user so they can use !control again.

        Args:
            user: Twitch username to unban from !control.
        """
        login = user.lstrip("@").lower()
        await self._ensure_switches_loaded()
        async with get_async_session() as session:
            removed = await unban_control_user(session, login)
        self._banned.pop(login, None)
        if not removed:
            await ctx.message.reply(f"{login} was not banned from !control.")
            return
        logger.info(f"!control unbanned {login} (by {ctx.message.author_login})")
        await ctx.message.reply(f"{login} can use !control again.")

    @command(name="control banned")
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_banned(self, ctx: CommandEvent):
        """List all Twitch users currently banned from !control."""
        await self._ensure_switches_loaded()
        if not self._banned:
            await ctx.message.reply("No one is banned from !control.")
            return
        await ctx.message.reply("Banned from !control: " + ", ".join(sorted(self._banned)))

    @command(name="control block", aliases=["control blacklist"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_block(self, ctx: CommandEvent, character: str):
        """Block one of the streamer's characters from !control.

        Args:
            character: Streamer character name to block from !control.
        """
        try:
            name = player_name(character).lower()
        except CommandRefused as e:
            await ctx.message.reply(str(e))
            return
        await self._ensure_switches_loaded()
        async with get_async_session() as session:
            await block_control_character(session, name, ctx.message.author_login)
        self._blocked.add(name)
        logger.info(f"!control blocked {name} (by {ctx.message.author_login})")
        await ctx.message.reply(f"{name} can no longer be controlled.")

    @command(name="control unblock", aliases=["control unblacklist"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_unblock(self, ctx: CommandEvent, character: str):
        """Unblock a character so !control can drive it again.

        Args:
            character: Streamer character name to unblock.
        """
        try:
            name = player_name(character).lower()
        except CommandRefused as e:
            await ctx.message.reply(str(e))
            return
        await self._ensure_switches_loaded()
        async with get_async_session() as session:
            removed = await unblock_control_character(session, name)
        self._blocked.discard(name)
        if not removed:
            await ctx.message.reply(f"{name} was not blocked.")
            return
        logger.info(f"!control unblocked {name} (by {ctx.message.author_login})")
        await ctx.message.reply(f"{name} can be controlled again.")

    @command(name="control blocked", aliases=["control blacklisted"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_blocked(self, ctx: CommandEvent):
        """List all characters currently blocked from !control."""
        await self._ensure_switches_loaded()
        if not self._blocked:
            await ctx.message.reply("No characters are blocked from !control.")
            return
        await ctx.message.reply("Blocked from !control: " + ", ".join(sorted(self._blocked)))

    @command(name="control")
    @parameter("game_command", greedy=True)
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def control(
        self,
        ctx: CommandEvent,
        character: str,
        game_command: str,
        *,
        channel: RFChannel = "this",
    ):
        """Run an allowlisted Ravenfall command on one of the streamer's characters.

        Verifies the target character is in town and not blocked, then sends the command directly to Ravenfall.

        Args:
            character: Streamer character name currently in the target town.
            game_command: Allowlisted Ravenfall command to run, e.g. !train fishing 90.
            channel: Target Ravenfall channel.
        """
        raw_text = ctx.message.text or game_command
        raw_char = character.lstrip("@").lower()

        await self._ensure_switches_loaded()
        if not self.is_enabled(channel.channel_id):
            await self._refuse(ctx, channel, raw_char, raw_text, "!control is currently disabled.")
            return

        if self.is_banned(ctx.message.author_login, ctx.message.author_id):
            await self._refuse(ctx, channel, raw_char, raw_text, "You can't use !control.")
            return

        try:
            char_name = player_name(character)
        except CommandRefused as e:
            await self._refuse(ctx, channel, raw_char, raw_text, str(e))
            return
        char_lower = char_name.lower()

        if self.is_blocked(char_lower):
            await self._refuse(ctx, channel, char_lower, raw_text, f"{char_name} can't be controlled.")
            return

        owner_characters = await get_owner_characters()
        if owner_characters is None:
            await self._refuse(
                ctx,
                channel,
                char_lower,
                raw_text,
                "Could not verify the streamer's characters right now.",
            )
            return

        if char_lower not in owner_characters:
            await self._refuse(
                ctx,
                channel,
                char_lower,
                raw_text,
                f"{char_name} is not one of the streamer's characters.",
            )
            return

        try:
            players = await channel.get_players()
        except Exception:
            logger.warning(f"Failed to query players for {channel.channel_name}", exc_info=True)
            players = None

        if players is None:
            await self._refuse(
                ctx,
                channel,
                char_lower,
                raw_text,
                "Could not check who is in this town right now.",
            )
            return

        players_in_town = {
            p["name"].strip().lower()
            for p in players
            if isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"].strip()
        }
        if char_lower not in players_in_town:
            await self._refuse(
                ctx,
                channel,
                char_lower,
                raw_text,
                f"{char_name} is not in {channel.channel_name}.",
            )
            return

        try:
            async with get_async_session() as session:
                sender_map = await get_channel_sender_map(
                    session,
                    channel.channel_id,
                    players_in_town,
                    safe=True,
                )
        except Exception:
            logger.warning("Failed to load channel sender map for !control", exc_info=True)
            sender_map = {}

        translate_ctx = TranslateContext(
            owner_characters=owner_characters,
            players_in_town=players_in_town,
            find_user=lambda name: sender_map.get(name.lower()),
        )

        try:
            game_cmd = translate(game_command, translate_ctx)
        except CommandRefused as e:
            await self._refuse(ctx, channel, char_lower, raw_text, str(e))
            return
        except Exception:
            logger.error(f"Unexpected error translating !control command {game_command!r}", exc_info=True)
            await self._refuse(ctx, channel, char_lower, raw_text, "Could not process that command.")
            return

        sender_target = (game_cmd.sender_name or char_lower).lower()

        async with AsyncExitStack() as stack:
            await stack.enter_async_context(self._character_lock(char_lower))
            if game_cmd.identifier in GIFT_IDENTIFIERS:
                await stack.enter_async_context(gift_lock(channel))

            sender = await get_sender_str(channel, sender_target, safe=True)
            if any(sender.get(flag) for flag in ELEVATED_SENDER_FLAGS):
                logger.error(f"Refusing to send !control message with elevated sender flags: {sender!r}")
                await self._refuse(ctx, channel, char_lower, raw_text, "Could not build a safe sender.")
                return

            payload = RavenBotMessageBuilder(
                sender=sender,
                identifier=game_cmd.identifier,
                content=game_cmd.content,
            ).build()

            timeout = (
                SILENT_COMMAND_TIMEOUT
                if game_cmd.identifier in SILENT_IDENTIFIERS
                else DEFAULT_COMMAND_TIMEOUT
            )
            try:
                await send_ravenfall(channel, payload, timeout=timeout, forward=True)
            except GameTimeoutError as e:
                if game_cmd.identifier not in SILENT_IDENTIFIERS:
                    await self._log_attempt(
                        channel=channel,
                        ctx=ctx,
                        character=char_lower,
                        raw_text=raw_text,
                        allowed=False,
                        identifier=game_cmd.identifier,
                        content=game_cmd.content,
                        sender_name=sender_target,
                        refusal_reason=str(e),
                    )
                    await ctx.message.reply("Ravenfall did not respond in time.")
                    return
            except CouldNotSendMessageError as e:
                await self._log_attempt(
                    channel=channel,
                    ctx=ctx,
                    character=char_lower,
                    raw_text=raw_text,
                    allowed=False,
                    identifier=game_cmd.identifier,
                    content=game_cmd.content,
                    sender_name=sender_target,
                    refusal_reason=str(e),
                )
                await ctx.message.reply("Could not reach Ravenfall right now.")
                return

        await self._log_attempt(
            channel=channel,
            ctx=ctx,
            character=char_lower,
            raw_text=raw_text,
            allowed=True,
            identifier=game_cmd.identifier,
            content=game_cmd.content,
            sender_name=sender_target,
            refusal_reason=None,
        )
