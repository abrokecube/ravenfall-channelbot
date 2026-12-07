"""Game cog with commands for Ravenfall control.

Provides restart, monitoring, backup and utility commands used to manage
Ravenfall servers and in-channel actions.
"""

from ..commands.events import CommandEvent, MessageEvent
from ..commands.global_context import GlobalContext
from ..commands.checks import MinPermissionLevel
from ..commands.converters import RangeInt, RFChannelConverter, RFItemConverter, TwitchUsername
from ..commands.decorators import command, checks, parameter, cooldown, on_message
from ..commands.cog import Cog
from ..commands.enums import UserRole, BucketType
from ..commands.exceptions import CommandError
# from ..commands import CommandEvent, Commands, checks, parameter, cooldown
# from ..commands_old.cog import Cog
# from ..command_enums import UserRole, BucketType
# from ..command_utils import HasRole, RangeInt
# from ..command_exceptions import CommandError

from ..ravenfallchannel import RFChannel
from ..ravenfallmanager import RFChannelManager
from ..ravenfallrestarttask import RestartReason
from ..ravenfallupdater import fetch_latest_release
from ..ravenfallshutdown import MIN_COUNTDOWN

from utils.format_time import format_seconds, TimeSize
from utils.utils import pl, pl2
from ..multichat_command import send_multichat_command, get_char_info, get_scroll_counts
from ..rf_webops_client import WebOpsClient
from ravenpy.ravenpy import Item
from ravenpy import ravenpy
from ravenpy.itemdefs import Items
from utils.utils import upload_to_bin
from ..models import RFChannelEvent, GameMultiplier
from ..message_templates import RavenBotTemplates
from ..middleman import send_to_server
from ..gameio import wait_for_message, GameTimeoutError
from ..gamelogs import LOG_FILES, PREV_LOG_FILES, paste_header, read_log, town_log_folder
from ..config import get_settings

import logging
logger = logging.getLogger(__name__)
import asyncio
from datetime import datetime, timezone
from typing import Dict

import re

# The game's answers to !tower scroll (TowerCommand.Scroll), and what !ts says
# for each. Only tower_scroll_read uses the scroll.
TOWER_SCROLL_REPLIES = {
    "tower_scroll_read": "Read a Tower Boss Scroll: every beaten tower boss is back!",
    "tower_scroll_back": "Every beaten tower boss is back already. The scroll was kept.",
    "tower_scroll_not_beaten": "This town hasn't beaten a tower boss yet. The scroll was kept.",
    "tower_scroll_none": "The helper character had no Tower Boss Scroll. Try again in a few seconds.",
    "tower_not_ready": "The tower isn't ready yet. Try again in a moment.",
}


def town_names(towns: list[RFChannel]) -> str:
    return ', '.join(town.channel_name for town in towns)


class GameCog(Cog):
    """Cog providing game control commands.

    Includes commands for restarting Ravenfall, managing monitoring and backups,
    and small utility actions such as refreshing town boosts.
    """

    help_doc = """
    Scroll usage, stream camera focus, town boosts, and town lifecycle controls (restarts, shutdowns, and updates).

    - **Viewer commands:** Use the streamer's Dungeon (`!ds`), Raid (`!rs`), EXP multiplier (`!exps`), Ferry (`!fs`), or Tower Boss (`!ts`) scrolls, check stock with `!channelscrolls`, focus the camera with `!showuser <player>`, refresh the town boost with `!updateboost`, or check scheduled restarts with `!rfrestartstatus`.
    - **Mod / Admin controls:** Schedule, postpone, or cancel restarts (`!rfrestart`, `!rfrestartpostpone`, `!rfrestartcancel`), toggle auto-restarts/quests/Ravebridge, shut down or start towns (`!rfshutdown`, `!rfstart`, `!rfstopall`, `!rfstartall`), run Ravenfall/RavenBot updates (`!rfupdate`), and get a town's game logs as paste links (`!rflogs`, `-p` for the previous session's).
    - Commands in this category also accept a `?` prefix in chat (e.g. `?ds`, `?rs`).
    """
    def __init__(self, event_manager, rf_webops_url="http://pc2-mobile:7102"):
        super().__init__(event_manager)
        self.rf_webops = WebOpsClient(rf_webops_url)
        self.web_op_lock = asyncio.Lock()
    
    @command(name="updateboost", aliases=["update", "refreshboost"])
    @parameter("all_", display_name="all", aliases=["a"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @cooldown(1, 20, [BucketType.CHANNEL])
    async def update(self, ctx: CommandEvent, *, channel: RFChannel = 'this', all_: bool = False):
        """Re-send the active town boost command in chat.

        Args:
            channel: Target channel (defaults to the current channel).
            all_: Refresh the town boost in every town.
        """
        channels = []
        if all_:
            channels = self.global_context.ravenfall_manager.channels
        else:
            channels = [channel]

        tasks = []
        for channel_ in channels:
            town_boost = await channel_.get_town_boost()
            if not town_boost:
                continue
            msg_text = f"{channel_.ravenbot_prefixes[0]}town {town_boost[0].skill.lower()}"
            tasks.append(channel_.send_chat_message(msg_text))
        await asyncio.gather(*tasks, return_exceptions=True)

    @command(
        name="rfrestartstatus",
        aliases=[
            'restartstatus', 
            'rsstatus', 
            'rf restart status',
            'rfrestart status',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def rfrestartstatus(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Show the current Ravenfall restart status for a town.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        restart_task = channel.restart_task
        ch = 'locked' if channel.channel_restart_lock.locked() else 'unlocked'
        gl = 'locked' if channel.global_restart_lock.locked() else 'unlocked'

        if restart_task is None:
            await ctx.message.reply("No restart task found.")
            return
        if restart_task.finished():
            await ctx.message.reply(f"Last restart task finished. (status: {restart_task.get_status().value}, ch: {ch}, gl: {gl})")
            return
        time_left = restart_task.get_time_left()
        if time_left <= 0:
            await ctx.message.reply(f"A restart is currently in progress. (status: {restart_task.get_status().value}, ch: {ch}, gl: {gl})")
            return
        task_label = restart_task.label
        out_text = f"Time left until restart: {format_seconds(time_left, TimeSize.LONG, 2, False)}."
        if task_label:
            out_text += f" Reason: {task_label}."
        if restart_task.future_pause_reason and not restart_task.paused():
            out_text += f" Will pause for {restart_task.future_pause_reason}."
        if restart_task.paused():
            if restart_task.pause_event_name:
                out_text += f" (paused: {restart_task.pause_event_name})"
            else:
                out_text += f" (paused)"
        await ctx.message.reply(out_text)

    @command(
        name="rfrestarttoggle",
        aliases=[
            'rfrestartauto',
            'rf restart auto',
            'rfrestart auto',
            'rf restart toggle',
            'rfrestart toggle',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def rfrestarttoggle(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Toggle scheduled automatic Ravenfall restarts for a town.

        Disabling auto-restart also cancels any pending automatic restart.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        old_value = channel.auto_restart
        channel.auto_restart = not channel.auto_restart
        await ctx.message.reply(f"Auto restart is now {'enabled' if channel.auto_restart else 'disabled'}.")
        if old_value == True:
            restart_task = channel.restart_task
            if restart_task and restart_task.reason == RestartReason.AUTO:
                restart_task.cancel()

    @command(
        name="rfravebridgetoggle",
        aliases=[
            'ravebridgetoggle',
            'rf ravebridge toggle',
            'ravebridge toggle',
            'rfravebridge auto',
            'rf ravebridge auto',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def rfravebridgetoggle(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Toggle automatically ending Ravebridge when it starts.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        channel.auto_end_ravebridge = not channel.auto_end_ravebridge
        await ctx.message.reply(
            f"Ravebridge auto-end is now {'enabled' if channel.auto_end_ravebridge else 'disabled'} "
            f"for {channel.channel_name}."
        )

    @command(
        name="rfquesttoggle",
        aliases=[
            'questtoggle',
            'rf quest toggle',
            'rfquest auto',
            'rf quest auto',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def rfquesttoggle(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Toggle automatically starting stream quests for a town.

        This setting only lasts until the bot restarts.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        channel.auto_stream_quests = not channel.auto_stream_quests
        await ctx.message.reply(
            f"Auto stream quests are now {'enabled' if channel.auto_stream_quests else 'disabled'} "
            f"for {channel.channel_name}."
        )

    @command(
        name="rfrestartcancel",
        aliases=[
            'rf restart cancel',
            'rfrestart cancel',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def rfrestartcancel(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Cancel the active Ravenfall restart task for a town.

        Does not cancel restarts held by a game update or town shutdown.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        if self.global_context.ravenfall_manager.game_updater.holding_restarts:
            await ctx.message.reply("A game update is in progress, use rfupdate --cancel instead.")
            return
        if channel in self.global_context.ravenfall_manager.town_shutdown.held:
            await ctx.message.reply(f"{channel.channel_name} is shut down, use rfshutdown cancel or rfstart instead.")
            return
        if not channel.cancel_restart():
            await ctx.message.reply("No restart task found.")
            return
        await ctx.message.reply("Restart task cancelled.")

    @command(
        name='rfrestartpostpone',
        aliases=[
            'rfrestart postpone',
            'rf restart postpone',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def rfrestartpostpone(self, ctx: CommandEvent, seconds: int = 5*60, *, channel: RFChannel = 'this'):
        """Postpone the active Ravenfall restart task for a town.

        Args:
            seconds: Seconds to delay the restart by (defaults to 300).
            channel: Target channel (defaults to the current channel).
        """
        restart_task = channel.restart_task
        if restart_task is None:
            await ctx.message.reply("No restart task found.")
            return
        restart_task.postpone(seconds)
        await ctx.message.reply(f"Restart task postponed by {seconds} seconds.")

    @command(
        name='rfrestart',
        aliases=[
            'rf restart',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("all_", display_name="all", aliases=["a"])
    @parameter("reason", aliases=["r"])
    @parameter("force", aliases=["f"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def rfrestart(self, ctx: CommandEvent, seconds: int = 30, *, reason: str = "User restart", channel: RFChannel = 'this', all_: bool = False, force: bool = False):
        """Queue a Ravenfall restart for one or all towns.

        Args:
            seconds: Countdown in seconds before the restart begins (defaults to 30).
            reason: Label shown as the restart reason.
            channel: Target channel (defaults to the current channel).
            all_: Queue the restart for every town.
            force: Force the restart even during dungeons, raids, or server issues.
        """
        towns = self.global_context.ravenfall_manager.channels if all_ else [channel]
        queued = [
            town for town in towns
            if town.queue_restart(seconds, label=reason, reason=RestartReason.USER, overwrite_same_reason=True, force=force)
        ]
        if not queued:
            await ctx.message.reply("Can't queue a restart right now.")
            return
        msg = f"Restart queued. Restarting in {seconds}s."
        if all_:
            msg = f"Restart queued for {town_names(queued)}. Restarting in {seconds}s."
        if force:
            msg += " (forced)"
        await ctx.message.reply(msg)

    @command(
        name="rfupdate",
        aliases=[
            'rf update',
            'gameupdate',
            'updategame',
        ]
    )
    @parameter("check", aliases=["c"])
    @parameter("force", aliases=["f"])
    @parameter("cancel", aliases=["x"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def rfupdate(self, ctx: CommandEvent, seconds: int = 120, *, check: bool = False, force: bool = False, cancel: bool = False):
        """Update Ravenfall and RavenBot and restart every town.

        Scroll uses are paused during the update, and towns wait for active
        dungeons and raids to finish before going down.

        Args:
            seconds: Restart countdown in seconds after all dungeons and raids finish (defaults to 120).
            check: Only check and report whether an update is available.
            force: Install the latest release even if towns appear up to date.
            cancel: Cancel an in-progress update before towns are stopped.
        """
        updater = self.global_context.ravenfall_manager.game_updater
        if cancel:
            cancelled = updater.cancel()
            await ctx.message.reply("Game update cancelled." if cancelled else "There is no update that can be cancelled.")
            return
        if updater.in_progress:
            await ctx.message.reply(f"A game update is already running ({updater.status}).")
            return
        if self.global_context.ravenfall_manager.town_shutdown.active:
            await ctx.message.reply("Some towns are shut down, use rfstartall first.")
            return

        try:
            release = await fetch_latest_release()
        except Exception as e:
            logger.error(f"Failed to check for a game update: {e}", exc_info=True)
            await ctx.message.reply(f"Failed to check for a game update: {e}")
            return

        installed = await updater.installed_versions()
        versions = ", ".join(sorted({version or "offline" for version in installed.values()}))
        # Offline towns count with the version they last ran
        outdated = release.is_newer_than({
            name: version or updater.known_versions.get(name) for name, version in installed.items()
        })
        status = f"Latest version: {release.version}, towns are on: {versions}."
        # None means no town is up to say what it runs, so installing costs no downtime
        if check or not (outdated or outdated is None or force):
            if outdated is None:
                status += " No town is online to compare with."
            elif not outdated:
                status += " Already up to date."
            await ctx.message.reply(status)
            return

        if updater.start(release, seconds, ctx.message.reply):
            await ctx.message.reply(f"{status} Preparing the update...")

    @command(
        name="rfshutdown",
        aliases=[
            'rf shutdown',
            'rfstop',
            'rf stop',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("all_", display_name="all", aliases=["a"])
    @parameter("force", aliases=["f"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def rfshutdown(self, ctx: CommandEvent, seconds: int = 120, *, channel: RFChannel = 'this', all_: bool = False, force: bool = False):
        """Shut down Ravenfall in one or all towns until started again.

        Args:
            seconds: Countdown in seconds before shutdown, minimum 25 (defaults to 120).
            channel: Target channel (defaults to the current channel).
            all_: Shut down every town.
            force: Shut down even during active dungeons and raids.
        """
        await self._stop_towns(ctx, None if all_ else channel, seconds, force)

    @command(
        name="rfstopall",
        aliases=[
            'rf stop all',
            'rfshutdown all',
            'rf shutdown all',
        ]
    )
    @parameter("force", aliases=["f"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def rfstopall(self, ctx: CommandEvent, seconds: int = 120, *, force: bool = False):
        """Shut down Ravenfall in every town until started again.

        Args:
            seconds: Countdown in seconds before shutdown, minimum 25 (defaults to 120).
            force: Shut down even during active dungeons and raids.
        """
        await self._stop_towns(ctx, None, seconds, force)

    @command(
        name="rfshutdowncancel",
        aliases=[
            'rfshutdown cancel',
            'rf shutdown cancel',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("all_", display_name="all", aliases=["a"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def rfshutdowncancel(self, ctx: CommandEvent, *, channel: RFChannel = 'this', all_: bool = False):
        """Cancel a pending Ravenfall shutdown before the town stops.

        Towns that have already finished shutting down remain stopped.

        Args:
            channel: Target channel (defaults to the current channel).
            all_: Cancel pending shutdowns for every town.
        """
        manager = self.global_context.ravenfall_manager
        pending = manager.town_shutdown.pending(manager.channels if all_ else [channel])
        if not pending:
            await ctx.message.reply("There is no shutdown to cancel.")
            return
        await self._start_towns(ctx, pending)

    @command(
        name="rfstart",
        aliases=[
            'rf start',
            'rfstartup',
            'rf startup',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("all_", display_name="all", aliases=["a"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def rfstart(self, ctx: CommandEvent, *, channel: RFChannel = 'this', all_: bool = False):
        """Start Ravenfall in a stopped town and lift its shutdown.

        Args:
            channel: Target channel (defaults to the current channel).
            all_: Start every stopped town.
        """
        manager = self.global_context.ravenfall_manager
        await self._start_towns(ctx, manager.channels if all_ else [channel])

    @command(
        name="rfstartall",
        aliases=[
            'rf start all',
            'rfstartup all',
            'rf startup all',
        ]
    )
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def rfstartall(self, ctx: CommandEvent):
        """Start Ravenfall in all stopped towns and lift any shutdowns."""
        await self._start_towns(ctx, self.global_context.ravenfall_manager.channels)

    async def _stop_towns(self, ctx: CommandEvent, channel: RFChannel | None, seconds: int, force: bool):
        """Shuts down one town, or every town if channel is None."""
        manager = self.global_context.ravenfall_manager
        if manager.game_updater.in_progress:
            await ctx.message.reply(f"A game update is running ({manager.game_updater.status}).")
            return
        seconds = max(seconds, MIN_COUNTDOWN)
        towns = manager.town_shutdown.stop(manager.channels if channel is None else [channel], seconds, force, ctx.message.reply)
        if not towns:
            await ctx.message.reply("The towns are already shut down." if channel is None else f"{channel.channel_name} is already shut down.")
            return
        msg = f"Shutting down {'all towns' if len(towns) == len(manager.channels) else town_names(towns)} in {seconds}s."
        if force:
            msg += " (forced)"
        await ctx.message.reply(f"{msg} Use {'rfshutdown cancel --all' if channel is None else 'rfshutdown cancel'} to cancel.")

    async def _start_towns(self, ctx: CommandEvent, towns: list[RFChannel]):
        manager = self.global_context.ravenfall_manager
        if manager.game_updater.in_progress:
            await ctx.message.reply(f"A game update is running ({manager.game_updater.status}).")
            return
        cancelled, starting = await manager.town_shutdown.start(towns)
        parts = []
        if cancelled:
            parts.append(f"Shutdown cancelled for {town_names(cancelled)}.")
        if starting:
            parts.append(f"Starting {town_names(starting)}...")
        await ctx.message.reply(" ".join(parts) or "There are no towns to start.")

    @command(
        name="rfbotrestart",
        aliases=[
            'rf bot restart',
            'rfbot restart',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def rfbotrestart(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Restart the RavenBot process for a town.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        await channel.restart_ravenbot()
        await ctx.message.reply("Okay")

    @command(
        name="rflogs",
        aliases=[
            'rflog',
            'gamelogs',
            'rf logs',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("prev", aliases=["p"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def rflogs(self, ctx: CommandEvent, *, channel: RFChannel = 'this', prev: bool = False):
        """Upload a town's game logs (ravenfall.log and Player.log) and reply with paste links.

        Args:
            channel: Target channel (defaults to the current channel).
            prev: Upload the previous session's logs (ravenfall-prev.log and Player-prev.log) instead.
        """
        settings = get_settings()
        folder = town_log_folder(
            channel.sandboxie_box,
            log_folder=settings.ravenfall_sandboxed_log_folder,
            sandboxed_folder=settings.ravenfall_sandboxed_folder,
        )
        if folder is None:
            await ctx.message.reply(
                f"Can't find {channel.channel_name}'s log folder: it needs a Sandboxie box and "
                "RAVENFALL_SANDBOXED_FOLDER or RAVENFALL_SANDBOXED_LOG_FOLDER."
            )
            return

        async def upload(name: str) -> str:
            try:
                log = await asyncio.to_thread(read_log, folder / name)
            except FileNotFoundError:
                return f"{name}: not found"
            except OSError as e:
                logger.warning("Couldn't read %s for %s", folder / name, channel.channel_name, exc_info=True)
                return f"{name}: couldn't read it ({e.strerror or e})"
            text = f"{paste_header(name, channel.channel_name, log)}\n\n{log.text}"
            url = await upload_to_bin(text, title=f"{name} • {channel.channel_name}")
            return f"{name}: {url}" if url else f"{name}: upload failed"

        names = PREV_LOG_FILES if prev else LOG_FILES
        results = await asyncio.gather(*(upload(name) for name in names))
        await ctx.message.reply(" • ".join(results))

    @command(
        name='togglebotmonitor',
        aliases=[
            'toggle bot monitor',
            'botmonitor toggle',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("all_", display_name="all", aliases=["a"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def togglebotmonitor(self, ctx: CommandEvent, *, channel: RFChannel = 'this', all_: bool = False):
        """Pause or resume RavenBot responsiveness monitoring.

        When using --all, every town is set to the target channel's new state.

        Args:
            channel: Target channel (defaults to the current channel).
            all_: Apply the new monitoring state to every town.
        """
        channel.monitoring_paused = not channel.monitoring_paused
        if all_:
            for channel_ in self.global_context.ravenfall_manager.channels:
                channel_.monitoring_paused = channel.monitoring_paused
            await ctx.message.reply("RavenBot monitoring is now " + ("PAUSED" if channel.monitoring_paused else "RESUMED") + " for all channels.")
        else:
            await ctx.message.reply("RavenBot monitoring is now " + ("PAUSED" if channel.monitoring_paused else "RESUMED") + " for this channel.")

    @command(
        name='backupstate',
        aliases=[
            'backup state',
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("all_", display_name="all", aliases=["a"])
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def backupstate(self, ctx: CommandEvent, *, channel: RFChannel = 'this', all_: bool = False):
        """Back up Ravenfall state data for one or all towns.

        Sends a resync command when RavenNest is online, then saves a dated copy
        of state-data.json.

        Args:
            channel: Target channel (defaults to the current channel).
            all_: Back up state data for every town.
        """
        if all_:
            tasks = []
            for channel in self.global_context.ravenfall_manager.channels:
                tasks.append(channel.backup_state_data_routine())
            await asyncio.gather(*tasks)
            await ctx.message.reply("Backed up all state data.")
        else:
            await channel.backup_state_data_routine()
            await ctx.message.reply("Backed up state data for this channel.")
            
    @command(name="ds")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def ds(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Use a shared Dungeon Scroll in the target town.

        Requires an empty scroll queue, no active dungeon or raid, and more than
        60 seconds before a restart.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        queue_len = channel.get_scroll_queue_length()
        if queue_len > 0:
            raise CommandError(f"There {pl2(queue_len, 'is', 'are', False)} currently {pl(queue_len, 'scrolls')} in the queue. Wait until the queue is empty.")
        scrolls = await get_scroll_counts(channel.channel_id)
        if scrolls["data"]["channel"]["Dungeon Scroll"] == 0:
            raise CommandError("Currently out of dungeon scrolls.")
        if channel.is_restarting():
            raise CommandError("Ravenfall is restarting")
        if channel.get_seconds_until_restart() <= 60:
            raise CommandError("Ravenfall will restart soon")
        if channel.event == RFChannelEvent.DUNGEON:
            raise CommandError("There is currently an active dungeon")
        if channel.event == RFChannelEvent.RAID:
            raise CommandError("There is currently an active raid")
        await send_multichat_command("?ds", "0", "", channel.channel_id, channel.channel_name)
    
    @command(name="rs")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def rs(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Use a shared Raid Scroll in the target town.

        Requires an empty scroll queue, no active dungeon or raid, and more than
        60 seconds before a restart.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        queue_len = channel.get_scroll_queue_length()
        if queue_len > 0:
            raise CommandError(f"There {pl2(queue_len, 'is', 'are', False)} currently {pl(queue_len, 'scrolls')} in the queue. Wait until the queue is empty.")
        scrolls = await get_scroll_counts(channel.channel_id)
        if scrolls["data"]["channel"]["Raid Scroll"] == 0:
            raise CommandError("Currently out of raid scrolls.")
        if channel.is_restarting():
            raise CommandError("Ravenfall is restarting")
        if channel.get_seconds_until_restart() <= 60:
            raise CommandError("Ravenfall will restart soon")
        if channel.event == RFChannelEvent.DUNGEON:
            raise CommandError("There is currently an active dungeon")
        if channel.event == RFChannelEvent.RAID:
            raise CommandError("There is currently an active raid")
        await send_multichat_command("?rs", "0", "", channel.channel_id, channel.channel_name)
    
    @command(name="exps")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def exps(self, ctx: CommandEvent, count: int = 99, *, channel: RFChannel = 'this'):
        """Use shared Exp Multiplier Scrolls to reach a 100x boost.

        Only spends the exact number of scrolls needed to reach 100x, and refuses
        if the current boost has under 80% time left or exceeds your limit.

        Args:
            count: Maximum number of scrolls to spend to reach 100x (defaults to 99).
            channel: Target channel (defaults to the current channel).
        """
        
        tasks = [
            channel.get_query("select * from multiplier"),
            self.global_context.ravennest.get_global_mult()
        ]
        m_client, m_server = await asyncio.gather(*tasks, return_exceptions=True)
        m_client: GameMultiplier
        m_server: ravenpy.ExpMult
        if isinstance(m_client, Exception) or not m_client:
            raise CommandError("Ravenfall is offline. Try again later.")
        if (isinstance(m_server, Exception)):
            raise CommandError("RavenNest is offline. Try again later.")

        scrolls = await get_scroll_counts(channel.channel_id)
        scrolls_remaining = scrolls["data"]["total"]["Exp Multiplier Scroll"]
        if scrolls_remaining == 0:
            raise CommandError("Currently out of exp multiplier scrolls.")

        if m_server.multiplier > 1:
            s_duration = (m_server.end_time - m_server.start_time).total_seconds()
            s_remaining = (m_server.end_time - datetime.now(tz=timezone.utc)).total_seconds()
        else:
            s_duration = 0
            s_remaining = 0
            
        if m_client["multiplier"] > 1:
            c_duration = m_client["duration"]
            c_remaining = m_client["timeleft"]
        else:
            c_duration = 0
            c_remaining = 0
        
        if c_duration >= s_duration:
            duration = c_duration
            remaining = c_remaining
            multiplier_value = m_client['multiplier']
        else:
            duration = s_duration
            remaining = s_remaining
            multiplier_value = m_server.multiplier
            
        if multiplier_value == 100:
            raise CommandError("Multiplier is already maxed.")
        
        count_ = 100 - multiplier_value
        if count_ > count:
            raise CommandError(f"The number of scrolls used must result in a 100x multiplier. ({count_} scrolls are needed)")
        if count_ > scrolls_remaining:
            raise CommandError(f"There are not enough scrolls in stock to reach 100x multiplier. (stock: {scrolls_remaining}, required: {count_})")
        
        elif multiplier_value > 1 and remaining / duration < 0.8:
            raise CommandError("Wait for the current multiplier to expire before using this command again.")
        
        
        await send_multichat_command(f"?exps {count_}", "0", "", channel.channel_id, channel.channel_name)
    
    @command(name="fs")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def fs(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Use a shared Ferry Scroll in the target town.

        Fails if a ferry boost is already active or Ravenfall is offline.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        f = await channel.get_query("select * from ferry")
        if not f:
            raise CommandError("Ravenfall is offline. Try again later.")
        
        scrolls = await get_scroll_counts(channel.channel_id)
        if scrolls["data"]["channel"]["Ferry Scroll"] == 0:
            raise CommandError("Currently out of ferry scrolls.")
        
        if f['boost']['isactive']:
            raise CommandError(f"There is currently an active ferry boost, ending in {format_seconds(f['boost']['remainingtime'], size=TimeSize.LONG, include_zero=False)}.")
        await send_multichat_command("?fs", "0", "", channel.channel_id, channel.channel_name)

    @command(name="ts")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def ts(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Use a shared Tower Boss Scroll in the target town.

        Calls back every beaten tower boss that is still away. The game keeps
        the scroll when no boss is away. Requires more than 60 seconds before
        a restart.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        scrolls = await get_scroll_counts(channel.channel_id)
        if scrolls.get("status") != 200:
            raise CommandError("Could not get the scroll stock. Try again later.")
        # a multichat build before v0.9.8 has no key for it
        if scrolls["data"]["channel"].get("Tower Boss Scroll", 0) == 0:
            raise CommandError("Currently out of tower boss scrolls.")
        if channel.is_restarting():
            raise CommandError("Ravenfall is restarting")
        if channel.get_seconds_until_restart() <= 60:
            raise CommandError("Ravenfall will restart soon")

        def scroll_reply(msg) -> bool:
            match = channel.rfloc.identify_string(msg['Format'])
            return match is not None and match.key in TOWER_SCROLL_REPLIES

        # Listen before sending so a quick reply isn't missed. The helper
        # character multichat picks isn't known here, so any reader's reply
        # in the town counts.
        waiter = asyncio.create_task(wait_for_message(channel, scroll_reply, timeout=15))
        await asyncio.sleep(0)  # let the waiter register
        try:
            await send_multichat_command("?ts", "0", "", channel.channel_id, channel.channel_name)
            response = await waiter
        except GameTimeoutError:
            return  # multichat or the game has said what went wrong
        finally:
            waiter.cancel()
        reply = TOWER_SCROLL_REPLIES[response.response_id]
        if response.response_id == "tower_scroll_read":
            args = response.response.get("Args") or []
            count = args[1] if len(args) > 1 else None
            if isinstance(count, str) and count.isdigit():
                count = int(count)
            if isinstance(count, int) and not isinstance(count, bool):
                reply = f"Read a Tower Boss Scroll: {count:,} tower {'boss' if count == 1 else 'bosses'} called back!"
        await ctx.message.reply(reply)

    @command(name="channelscrolls", aliases=['sharedscrolls'])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def scrolls(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Show the available shared scroll stock for a town.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        scrolls = await get_scroll_counts(channel.channel_id)
        scroll_names = {
            "Raid Scroll": "channel",
            "Dungeon Scroll": "channel",
            "Exp Multiplier Scroll": "total",
            "Ferry Scroll": "channel",
            # v0.9.8; a multichat build without it returns no key
            "Tower Boss Scroll": "channel",
        }
        scroll_list = []
        for name, scope in scroll_names.items():
            count = scrolls["data"][scope].get(name, 0)
            scroll_list.append(f"{pl(count, name)}")
        await ctx.message.reply(f"Available channel scrolls: {', '.join(scroll_list)}")
        
    @on_message(lambda e: re.match(r"^\?(rs|ds|exps|fs|ts)", e.text, re.IGNORECASE))
    async def scrolls_use_aliases(self, ctx: MessageEvent, result: re.Match):
        await self.event_manager.execute_text(ctx.text[1:], ctx)
        
    @on_message(lambda e: re.match(r"^\?scrolls(?P<args>.*)", e.text, re.IGNORECASE))
    async def scrolls_aliases(self, ctx: MessageEvent, result: re.Match):
        await self.event_manager.execute_text(f"channelscrolls{result.group('args')}", ctx)

    @on_message(lambda e: re.match(r"^\?show(?P<args>.*)", e.text, re.IGNORECASE))
    async def show_char_alias(self, ctx: MessageEvent, result: re.Match):
        await self.event_manager.execute_text(f"showuser{result.group('args')}", ctx)
        await self.event_manager.execute_text(f"character {result.group('args')}", ctx)

    @command(name="showuser", aliases=["showchar", "showcharacter"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def showuser(self, ctx: CommandEvent, user: TwitchUsername, *, channel: RFChannel = 'this'):
        """Focus the in-game camera on a player's character.

        Args:
            user: Twitch username of the player to observe.
            channel: Target channel (defaults to the current channel).
        """
        if not user or not isinstance(user, str) or len(user) == 0:
            raise CommandError("You must specify a username.")
        msg = RavenBotTemplates.observe(username=user)
        await send_to_server(channel.middleman_connection_id, msg)

    @command(name="restockscrolls")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("item", regex=r"^([a-zA-Z ]|2[hH])+$", converter=RFItemConverter)
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def restockscrolls(self, ctx: CommandEvent, item: Item, count: int, *, channel: RFChannel = 'this'):
        """Redeem scrolls from the loyalty shop to restock shared stock.

        Supports Exp Multiplier, Raid, and Dungeon Scrolls; exp scrolls draw from
        all towns while raid and dungeon scrolls use the target town.

        Args:
            item: Scroll item to redeem (Exp Multiplier, Raid, or Dungeon Scroll).
            count: Number of scrolls to redeem.
            channel: Target channel (defaults to the current channel).
        """
        if self.web_op_lock.locked():
            raise CommandError("There is currently an ongoing operation. Try again later.")
        
        if item.id not in (Items.ExpMultiplierScroll.value, Items.RaidScroll.value, Items.DungeonScroll.value):
            raise CommandError("Item must be an exp, raid or dungeon scroll.")
        
        use_all_users = False
        if item.id == Items.ExpMultiplierScroll.value:
            use_all_users = True
            
        chars = await get_char_info()
        if chars['status'] != 200:
            raise CommandError("Could not get character info.")
        
        char_list = []
        users_used = set()
        for char in chars["data"]:
            username = char["user_name"]
            if char["channel_id"] == channel.channel_id and not username in users_used:
                char_list.append({"username": username, "id": str(char['index'])})
                users_used.add(username)
        if use_all_users:
            for char in chars["data"]:
                username = char["user_name"]
                if not username in users_used:
                    char_list.append({"username": username, "id": str(char['index'])})
                    users_used.add(username)

        await ctx.message.reply(f"Restocking {count}x {item.name}, please wait...")
        item_id_map = {
            Items.ExpMultiplierScroll.value: "exp_multiplier_scroll",
            Items.RaidScroll.value: "raid_scroll",
            Items.DungeonScroll.value: "dungeon_scroll",
        }
        try:
            async with self.web_op_lock:
                result = await self.rf_webops.redeem_items(item_id_map[item.id], count, char_list)
        except asyncio.TimeoutError:
            raise CommandError("Task timed out.")
        if result['status'] == "success":
            await ctx.message.reply(f"Successfully restocked {sum(result['redeemed'].values())}x {item.name}.")
        else:
            raise CommandError("Failed to restock scrolls.")

    @command(name="countloyaltypoints")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def countloyaltypoints(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Count loyalty points across all tracked characters.

        Takes a few minutes to run and posts a paste link breaking down points
        in the target town and across all towns.

        Args:
            channel: Target channel (defaults to the current channel).
        """
        if self.web_op_lock.locked():
            raise CommandError("There is currently an ongoing operation. Try again later.")

        chars = await get_char_info()
        if chars['status'] != 200:
            raise CommandError("Could not get character info.")
        channel_char_list = set()
        char_list = set()
        for char in chars["data"]:
            if char["channel_id"] == channel.channel_id:
                channel_char_list.add(char["user_name"])
            char_list.add(char['user_name'])
        await ctx.message.reply(f"Counting loyalty points, please wait...")
        try:
            async with self.web_op_lock:
                result = await self.rf_webops.get_total_loyalty_points(tuple(char_list))
        except asyncio.TimeoutError:
            raise CommandError("Task timed out.")
        if result['status'] != "success":
            raise CommandError("Failed to get loyalty points.")
        
        out_str = []
        out_str.append(f"Loyalty points info for {channel.channel_name}")
        out_str.append("")
        points_in_channel = 0
        total_points = 0
        for char_name in channel_char_list:
            points = result['breakdown'].get(char_name, 0)
            if points == -1:
                out_str.append(f"{char_name}: Failed to get points")
                continue
            points_in_channel += points
            total_points += points
            out_str.append(f"{char_name}: {points:,} points")
        out_str.append("")
        out_str.append("Characters not in this channel:")
        for char_name in char_list - channel_char_list:
            points = result['breakdown'].get(char_name, 0)
            if points == -1:
                out_str.append(f"{char_name}: Failed to get points")
                continue
            total_points += points
            out_str.append(f"{char_name}: {points:,} points")
        out_str.append("")
        out_str.append(f"Points in {channel.channel_name}: {points_in_channel:,} points")
        out_str.append(f"Total: {total_points:,} points")
        out_str.append("")
        out_url = await upload_to_bin("\n".join(out_str))
        await ctx.message.reply(
            f"In this channel: {points_in_channel:,} points – Total: {result['total_points']:,} points – Breakdown: {out_url}"
        )
    
    @command()
    @parameter("user", converter=TwitchUsername)
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def healbump(self, ctx: CommandEvent, user: str, *, channel: RFChannel = 'this'):
        """Unstick a player who stopped earning exp by re-sending sail and train.

        Sends sail and train commands as the player and returns them to their
        original island if needed; skips players who are sailing, dueling, or on
        Mangrove or Ravebridge.

        Args:
            user: Username of the player to unstick.
            channel: Target channel (defaults to the current channel).
        """
        query_result = await channel.get_query(f"select id, island, training, sailing, induel from players where name = '{user}'")
        if not query_result:
            raise CommandError("User not found")
        if query_result['sailing']:
            raise CommandError("User is sailing")
        if query_result.get('induel'):
            raise CommandError("User is in a duel")
        island = (query_result.get('island') or '').lower()
        if island in ("mangrove", "ravebridge"):
            raise CommandError(f"User is on the {island} island")
        sender = await channel.build_sender_from_character_id(query_result['id'])
        await send_to_server(
            channel.middleman_connection_id,
            RavenBotTemplates.sail(sender)
        )
        await send_to_server(
            channel.middleman_connection_id,
            RavenBotTemplates.train(sender, query_result['training'])
        )
        while True:
            await asyncio.sleep(0.5)
            query2_result = await channel.get_query(f"select id, island, training, sailing from players where name = '{user}'")
            if not query2_result:
                raise CommandError("User not found")
            if not query2_result['sailing']:
                break
        if query2_result['island'] != query_result['island']:
            await send_to_server(
                channel.middleman_connection_id,
                RavenBotTemplates.sail_to(sender, query_result['island'])
            )
