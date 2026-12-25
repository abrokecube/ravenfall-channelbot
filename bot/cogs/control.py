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

from bot.chatplayer import by_character, character_owners, only_one_named
from bot.commands.bans import FoundUser, find_user
from bot.commands.checks import MinPermissionLevel
from bot.commands.cog import Cog
from bot.commands.converters import RFChannelConverter
from bot.commands.decorators import checks, command, parameter
from bot.commands.enums import UserRole
from bot.commands.events import CommandEvent, MessageEvent
from bot.commands.exceptions import CommandError
from bot.config import TWITCH, get_settings
from bot.gamecommands import CommandRefused, TranslateContext, translate
from bot.gamecommands.parsers import player_name
from bot.gameio import (
    CouldNotSendMessageError,
    GameTimeoutError,
    get_sender_str,
    send_ravenfall,
)
from bot.gifting import gift_lock
from bot.identity import chat_platform, is_owner_user
from bot.helpers.registry import HelperCharacter, StockUnknown
from bot.message_builders import RavenBotMessageBuilder
from bot.ravenfallchannel import RFChannel
from database.session import get_async_session
from utils.utils import upload_to_bin
from database.utils import (
    CONTROL_SWITCH_GLOBAL,
    block_control_character,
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

# What a ban from !control is saved as in the command bans (bot/commands/bans.py).
BAN_TARGET = "control"


ELEVATED_SENDER_FLAGS = (
    "IsBroadcaster",
    "IsModerator",
    "IsGameAdministrator",
    "IsGameModerator",
)


async def get_helpers(manager) -> list[HelperCharacter] | None:
    """The streamer's helper characters from `manager.helper_source`, or None if it can't tell who they are."""
    try:
        return await manager.helper_source.characters()
    except StockUnknown as e:
        logger.warning(f"Couldn't get the streamer's characters: {e}")
    except Exception:
        logger.warning("Couldn't get the streamer's characters", exc_info=True)
    return None


def get_owner_characters(helpers: list[HelperCharacter] | None) -> set[str] | None:
    """Return lowercase logins of the streamer's own characters.

    The helper characters (`get_helpers`) plus `OWNER_TWITCH_USERNAME` from settings. Fails
    closed: None if it isn't known who the helpers are.
    """
    if helpers is None:
        return None

    owners = {char.login.strip().lower() for char in helpers}
    owner_login = (get_settings().owner_twitch_username or "").strip().lower()
    if owner_login:
        owners.add(owner_login)
    return owners


async def controllable_players(channel: RFChannel, helpers: list[HelperCharacter], players: list[dict]) -> set[str]:
    """Lowercase names of the players in a Kick town that are the streamer's.

    Their characters say so: another player there can have a helper's name. A name two players
    share is left out, as the game would pick one of them.
    """
    players = [p for p in players if isinstance(p, dict) and p.get("id") and isinstance(p.get("name"), str)]
    own = {char.char_id.lower() for char in helpers if char.char_id}
    owners = await character_owners(p["id"] for p in players)
    own |= {char_id for char_id, user_id in owners.items() if is_owner_user(user_id)}
    return {
        p["name"].strip().lower() for p in players
        if str(p["id"]).lower() in own and only_one_named(players, p["name"])
    }


class ControlCog(Cog):
    """Cog for `!control <character> !<game command ...>` and its admin kill switch."""

    help_doc = """
    Run allowlisted Ravenfall game commands on the streamer's own characters in a town: `!control <character> !<game command ...>` (add `-c=<town>` to target another town).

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
            except Exception:
                logger.error("Failed to load !control switches; treating !control as off", exc_info=True)
                return
            self._global_enabled = saved.pop(CONTROL_SWITCH_GLOBAL, False)
            self._town_enabled = saved
            self._blocked = blocked
            self._switches_loaded = True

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
        helpers = await get_helpers(self.global_context.ravenfall_manager)
        owner_characters = get_owner_characters(helpers)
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
        if by_character(channel, TWITCH):
            owner_characters = await controllable_players(channel, helpers, players)
        # The character number of each account's character in this town. If two were last
        # seen here, the one that is known to be in the game comes last and stays.
        numbers = {
            char.login.strip().lower(): char.index
            for char in sorted(helpers, key=lambda c: c.in_game is True)
            if char.town_id == str(channel.channel_id) and char.index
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
            f"Controllable characters in {channel.channel_name} "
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

    async def _find_user(self, msg: MessageEvent, user: str) -> FoundUser | None:
        """The user a command names. Replies and returns None when that isn't one."""
        try:
            return await find_user(self.global_context, user, prefer=chat_platform(msg))
        except CommandError as e:
            await msg.reply(f"{e}.")
            return None

    @command(name="control ban")
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_ban(self, ctx: CommandEvent, user: str):
        """Ban a user from running !control commands.

        Args:
            user: Username to ban from !control, or kick:name or twitch:name.
        """
        found = await self._find_user(ctx.message, user)
        if found is None:
            return
        await self.global_context.command_bans.ban(
            found.login, found.user_id, [BAN_TARGET], added_by=ctx.message.author_login, platform=found.platform,
        )
        await ctx.message.reply(f"{found.name} can no longer use !control.")

    @command(name="control unban")
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_unban(self, ctx: CommandEvent, user: str):
        """Unban a user so they can use !control again.

        Args:
            user: Username to unban from !control, or kick:name or twitch:name.
        """
        bans = self.global_context.command_bans
        found = await self._find_user(ctx.message, user)
        if found is None:
            return
        removed = await bans.unban(
            found.login, found.user_id, [BAN_TARGET], by=ctx.message.author_login, platform=found.platform,
        )
        if bans.is_banned(found.login, found.user_id, BAN_TARGET, found.platform):
            await ctx.message.reply(f"{found.name} is banned from every command. !cmdunban lifts that.")
            return
        if not removed:
            await ctx.message.reply(f"{found.name} was not banned from !control.")
            return
        await ctx.message.reply(f"{found.name} can use !control again.")

    @command(name="control banned")
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def control_banned(self, ctx: CommandEvent):
        """List all users currently banned from !control."""
        banned = self.global_context.command_bans.logins_banned_from(BAN_TARGET)
        if not banned:
            await ctx.message.reply("No one is banned from !control.")
            return
        await ctx.message.reply("Banned from !control: " + ", ".join(banned))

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

        try:
            char_name = player_name(character)
        except CommandRefused as e:
            await self._refuse(ctx, channel, raw_char, raw_text, str(e))
            return
        char_lower = char_name.lower()

        if self.is_blocked(char_lower):
            await self._refuse(ctx, channel, char_lower, raw_text, f"{char_name} can't be controlled.")
            return

        helpers = await get_helpers(self.global_context.ravenfall_manager)
        owner_characters = get_owner_characters(helpers)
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
        if by_character(channel, TWITCH):
            owner_characters = await controllable_players(channel, helpers, players)
        if char_lower not in players_in_town or char_lower not in owner_characters:
            await self._refuse(
                ctx,
                channel,
                char_lower,
                raw_text,
                f"{char_name} is not in {channel.channel_name}.",
            )
            return

        sender_map = {}
        try:
            # Those are Twitch ids. In a Kick town the game finds players by name
            if channel.on_twitch:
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

        reply = ""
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
                response = await send_ravenfall(channel, payload, timeout=timeout, forward=True)
                reply = response.formatted_response if channel.link.hosted is True else ""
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
        if reply:
            # The hosted RavenBot isn't given the game's answer to what the bot sent
            await ctx.message.reply(reply)
