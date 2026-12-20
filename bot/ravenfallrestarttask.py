from __future__ import annotations

import time
import asyncio
from utils.format_time import format_seconds, TimeSize
from enum import Enum
from typing import Awaitable, Callable, List, Tuple, TYPE_CHECKING
from .models import RFChannelEvent, RFChannelSubEvent
import logging

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .ravenfallchannel import RFChannel
    from .ravenfallmanager import RFChannelManager

class RestartReason(Enum):
    AUTO = "auto_restart"
    USER = "user_restart"
    UNRESPONSIVE = "unresponsive"
    MULTIPLIER_DESYNC = "multiplier_desync"
    ITEM_DESYNC = "item_desync"
    MEMORY_USE = "memory_use"
    GAME_UPDATE = "game_update"
    SHUTDOWN = "shutdown"
    NOT_RUNNING = "not_running"  # The game's process isn't running, as after a reboot or a crash
    LONG_FREEZES = "long_freezes"  # Its loading freezes have grown too long (bot/freezewatch.py)


# How long a restart of a game that isn't running waits for RavenNest and the
# update check. After a reboot the network can still be coming up, but the town
# is down until it starts.
NOT_RUNNING_MAX_WAIT = 60


class PreRestartEvent(Enum):
    WARNING = "warning"
    PRE_RESTART = "pre_restart"

class RestartStatus(Enum):
    IDLE = "idle"
    WAITING = "waiting"
    RESTARTING = "restarting"
    FINISHED = "finished"
    PAUSED = "paused"
    

WARNING_MSG_TIMES: List[Tuple[int, PreRestartEvent]] = (
    (120, PreRestartEvent.WARNING), 
    (30, PreRestartEvent.WARNING),
    (20, PreRestartEvent.PRE_RESTART)
)

class RFRestartTask:
    def __init__(
        self,
        channel: RFChannel,
        manager: RFChannelManager,
        time_to_restart: int | None = 0,
        mute_countdown: bool = False,
        label: str = "",
        reason: RestartReason | None = None,
        force: bool = False,
        before_start: Callable[[], Awaitable[None]] | None = None
    ):
        self.channel = channel
        self.manager = manager
        self.time_to_restart = time_to_restart
        if self.time_to_restart is None:
            self.time_to_restart = WARNING_MSG_TIMES[0][0]
        self.start_t = 0
        self.waiting_task: asyncio.Task = None
        self.event_watch_task: asyncio.Task = None
        self.done = False
        self._paused = False
        self._pause_time = 0
        self._pause_start = 0
        self.pause_event_name = ""
        self.future_pause_reason = ""
        self.mute_countdown: bool = mute_countdown
        self.label: str = label
        self.reason: RestartReason | None = reason
        self.force: bool = force
        # Stops the game without starting it again
        self.shutting_down: bool = reason == RestartReason.SHUTDOWN
        # Starts a game that isn't running: there are no events to wait for
        self.not_running: bool = reason == RestartReason.NOT_RUNNING
        self.pre_restart_done = False
        # Runs when the countdown is over, and can hold back the restart
        self.before_stop: Callable[[], Awaitable[None]] | None = None
        # Runs once the game has been stopped, before it gets started again
        self.before_start = before_start
        # Tasks that must stop their game together with this one. If any of them
        # is held up by an event, this one waits with it.
        self.peers: List[RFRestartTask] = []
        self.own_event: str = ""
        self._status: RestartStatus = RestartStatus.IDLE
        self.event_watch_lock = asyncio.Lock()
        self.sent_initial_announcement = False
        self.sent_reason = False

    def start(self):
        if not self.done:
            if self.waiting_task and not self.waiting_task.done():
                self.waiting_task.cancel()
            if self.event_watch_task and not self.event_watch_task.done():
                self.event_watch_task.cancel()
        self.start_t = time.time()
        self.waiting_task = asyncio.create_task(self._waiting())
        self.event_watch_task = asyncio.create_task(self._event_watcher())

    def cancel(self):
        self.waiting_task.cancel()
        self.event_watch_task.cancel()
        self.done = True

    async def wait(self):
        """Wait until the restart task is finished."""
        if self.waiting_task:
            try:
                await self.waiting_task
            except asyncio.CancelledError:
                pass

    async def _waiting(self):
        warning_idx = -1
        self._status = RestartStatus.WAITING
        while True:
            await asyncio.sleep(1)
            if self._paused:
                continue
            time_left = self.get_time_left()
            if time_left <= 0:
                break
            new_warning_idx = -1
            for i, (x, _) in enumerate(WARNING_MSG_TIMES):
                if time_left < x:
                    new_warning_idx = i
            if new_warning_idx != warning_idx:
                if new_warning_idx >= 0 and new_warning_idx > warning_idx:
                    for i in range(warning_idx + 1, new_warning_idx + 1):
                        # A game that isn't running has nobody to make leave
                        if WARNING_MSG_TIMES[i][1] == PreRestartEvent.PRE_RESTART and not self.not_running:
                            self.pre_restart_done = True
                            try:
                                await self.channel._ravenfall_pre_restart()
                            except Exception as e:
                                logger.error(f"Failed to run pre restart for {self.channel.channel_name}: {e}", exc_info=True)
                    if WARNING_MSG_TIMES[new_warning_idx][1] == PreRestartEvent.WARNING and time_left > 7 and not self.mute_countdown:
                        msg = f"{self._verb()} Ravenfall in {format_seconds(time_left, TimeSize.LONG, 2, False)}!"
                        if (not self.sent_reason) and self.label:
                            msg += f" Reason: {self.label}"
                            
                        if not self.sent_initial_announcement:
                            await self.channel.send_announcement(msg)
                            self.sent_initial_announcement = True
                        else:
                            await self.channel.send_chat_message(msg, ignore_error=True)
                            
                        if not self.sent_reason:
                            self.sent_reason = True
                warning_idx = new_warning_idx
        async with self.event_watch_lock:  # wait for any pending events to be processed
            pass
        if self.before_stop:
            await self.before_stop()
        await self._execute()

    async def _event_watcher(self):
        event_type = ""
        action = "Shutdown" if self.shutting_down else "Restart"
        messages = {
            "server_down": f"{action} postponed due to server being offline.",
            "updater_down": f"{action} postponed due to update check failing.",
            "dungeon": f"{action} postponed due to dungeon.",
            "dungeon_prep": f"{action} postponed due to dungeon being prepared.",
            "raid": f"{action} postponed due to raid.",
            "tower": f"{action} postponed due to a tower boss fight.",
            "pirates": f"{action} postponed due to the pirate raid on the banana island.",
            "treasure": f"{action} postponed due to the treasure hunt on the banana island.",
            "error": f"{action} postponed due to an error while checking Ravenfall status.",
            "peer_busy": f"{action} postponed; waiting for another town to be ready.",
        }
        names = {
            "server_down": "server offline",
            "updater_down": "update check failed",
            "dungeon": "dungeon",
            "dungeon_prep": "dungeon being prepared",
            "raid": "raid",
            "tower": "tower boss fight",
            "pirates": "pirate raid",
            "treasure": "treasure hunt",
            "error": "error checking status",
            "peer_busy": "waiting for another town",
        }
        while True:
            old_event_type = event_type
            event_type = ""
            async with self.event_watch_lock:
                await asyncio.sleep(2)
                if self.done:
                    return

                if self.force:
                    continue

                if self.manager.game_updater.blocks_restart(self.reason):
                    logger.info(f"Cancelling the restart of {self.channel.channel_name}, a game update is available")
                    if self.sent_initial_announcement:
                        await self.channel.send_chat_message(
                            f"{action} cancelled, a game update is available.", ignore_error=True
                        )
                    self.cancel()
                    return

                time_left = self.get_time_left()
                try:
                    # The events of a game that isn't running are left over from before it stopped
                    if not self.not_running:
                        if self.channel.sub_event == RFChannelSubEvent.DUNGEON_PREPARE:
                            event_type = "dungeon_prep"
                        # The event routine sets dungeon and raid to None when a query fails,
                        # before it updates event, so read them as they are now
                        dungeon, raid = self.channel.dungeon, self.channel.raid
                        if self.channel.event == RFChannelEvent.DUNGEON and dungeon and dungeon['players'] > 0:
                            event_type = "dungeon"
                        elif self.channel.event == RFChannelEvent.RAID and raid and raid["players"] > 0:
                            event_type = "raid"
                        elif self.channel.tower_boss_attempt():
                            event_type = "tower"
                        # v0.9.8.4a banana island events: "pirates", "treasure" or "". A query,
                        # so only asked once the warnings are near, while paused, or when other
                        # towns wait on this one's own_event
                        near = time_left <= WARNING_MSG_TIMES[0][0] + 10 or self._paused or self.peers
                        if not event_type and near:
                            event_type = await self.channel.mangrove_event()
                    # These only matter to a game that has to log back in
                    waited_long_enough = self.not_running and time.time() - self.start_t >= NOT_RUNNING_MAX_WAIT
                    if not self.shutting_down and not waited_long_enough:
                        if not self.manager.ravennest_is_online:
                            event_type = "server_down"
                        if time_left < 35 and not await self.manager.check_update_endpoint():
                            event_type = "updater_down"

                    self.own_event = event_type
                    if not event_type and not self.not_running and any(peer.own_event for peer in self.peers):
                        event_type = "peer_busy"

                    if event_type:
                        self.future_pause_reason = names[event_type]
                    else:
                        self.future_pause_reason = ""
                except Exception as e:
                    logger.error(f"Error checking restart pause events for {self.channel.channel_name}: {e}", exc_info=True)
                    event_type = "error"

                if (time_left > WARNING_MSG_TIMES[0][0]) and not self._paused:
                    continue

                if not event_type:
                    if self._paused:
                        self.unpause()
                        time_left = self.get_time_left()
                        # Time for chat to hear about it, if there is a chat and a game running
                        if time_left < 60 and not self.not_running and self.channel.has_chat:
                            self.time_to_restart += 60 - time_left
                            time_left = self.get_time_left()
                        await self.channel.send_announcement(
                            f"Resuming {action.lower()}. {self._verb()} in {format_seconds(time_left, TimeSize.LONG, 2, False)}.",
                        )
                else:
                    if (not self._paused) or old_event_type != event_type:
                        self.pause(names[event_type])
                        await self.channel.send_chat_message(
                            messages[event_type],
                            ignore_error=True
                        )

    async def _execute(self):
        self.event_watch_task.cancel()
        self._status = RestartStatus.RESTARTING
        try:
            if self.shutting_down:
                await self.channel._stop_ravenfall()
            else:
                await self.channel._restart_ravenfall(
                    run_pre_restart=False,
                    run_post_restart=True,
                    restart_task=self,
                    before_start=self.before_start
                )
        except Exception as e:
            logger.error(f"Failed to restart Ravenfall for {self.channel.channel_name}: {e}", exc_info=True)
        self.done = True
        self._status = RestartStatus.FINISHED

    def _verb(self):
        return "Shutting down" if self.shutting_down else "Restarting"

    def finished(self):
        return self.done

    def paused(self):
        return self._paused
    
    def get_time_left(self):
        pause_time = self._pause_time
        if self._paused:
            pause_time += time.time() - self._pause_start
        return self.time_to_restart - (time.time() - self.start_t - pause_time)
    
    def pause(self, event_name: str = ""):
        if not self._paused:
            self._paused = True
            self._pause_start = time.time()
            self.pause_event_name = event_name

    def unpause(self):
        if self._paused:
            self._paused = False
            self._pause_time += time.time() - self._pause_start
            self.pause_event_name = ""

    def get_status(self):
        if self._paused:
            return RestartStatus.PAUSED
        if self.done:
            return RestartStatus.FINISHED
        return self._status

    def postpone(self, seconds: int):
        self.time_to_restart += seconds
