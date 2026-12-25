"""`remind` from ravenhelper-bot: one-shot chat reminders.

Ported from the helper's ``components/reminders.py``. A reminder is kept in
memory in an end-time heap, so the earliest one fires first, and in the
``reminders`` table so it survives a restart. It goes to the chat it was set in:
through ``twitchAPI``'s chat by channel name, or ``KickConnection`` by the town's
key. A send that fails is retried until it works. A stored reminder for a channel the bot no longer sits in is dropped.
"""

from __future__ import annotations

import asyncio
import heapq
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import select

from database import models
from database.session import get_async_session
from utils.format_time import TimeSize, format_seconds, format_timedelta
from utils.parse_duration import parse_time
from utils.utils import pl, strjoin, truncate_sentence

from ...commands.cog import Cog
from ...commands.decorators import command, cooldown
from ...commands.enums import Prefixes
from ...commands.events import CommandEvent
from ...config import KICK, TWITCH
from ...identity import UserChange, chat_platform, subscribe
from ...kick.sending import SendStatus

logger = logging.getLogger(__name__)

# How often the timer looks for due reminders and the retry loop runs, as in the helper.
TIMER_INTERVAL = 0.25
UNSENT_RETRY_INTERVAL = 10
# The shortest reminder the helper accepted.
MIN_REMINDER_SECONDS = 10
DESCRIPTION_LIMIT = 50


@dataclass
class Reminder:
    """One reminder, in memory and as a ``reminders`` row."""

    user_name: str
    user_id: str
    channel_name: str
    channel_id: str
    description: str
    start_time: datetime
    end_time: datetime
    id: int = None
    platform: str = TWITCH

    def to_model_obj(self) -> models.Reminder:
        return models.Reminder(
            description=self.description,
            start_time=self.start_time,
            end_time=self.end_time,
            user_id=self.user_id,
            user_name=self.user_name,
            channel_id=self.channel_id,
            channel_name=self.channel_name,
            platform=None if self.platform == TWITCH else self.platform,
        )

    @staticmethod
    def from_model_obj(obj: models.Reminder) -> "Reminder":
        return Reminder(
            user_name=obj.user_name,
            user_id=obj.user_id,
            channel_name=obj.channel_name,
            channel_id=obj.channel_id,
            description=obj.description,
            start_time=obj.start_time,
            end_time=obj.end_time,
            id=obj.id,
            platform=obj.platform or TWITCH,
        )

    def __lt__(self, value: "Reminder"):
        return self.end_time < value.end_time


class UnsentMessage(NamedTuple):
    channel_name: str
    reminder_id: int
    message_content: str
    channel_id: str = ""
    platform: str = TWITCH


class ReminderCog(Cog):
    """Reminders, on both the `!` and `?` prefixes.

    `!remind 90 water the plants` pings you 90 minutes later in the same
    channel. `!remind status` lists what you have waiting.
    """

    default_dispatchers = Prefixes.BOTH

    help_doc = """
    Personal one-shot reminders that ping you in the current channel when time is up (works with `!` or `?`).

    - **Set a reminder:** `?remind <duration> [description]` (e.g. `?remind 90 check ferry`, `?remind 1h30m dungeon`). Bare numbers count as minutes; units like `s`, `m`, `h`, `d`, or `mm:ss` / `hh:mm:ss` are also supported. Minimum duration is 10 seconds.
    - **Check active reminders:** `?remind status` (or `?remind list`) shows your pending reminders in this channel.
    """

    def __init__(self, event_manager):
        super().__init__(event_manager)
        self.active_reminders: list[Reminder] = []
        self.active_reminders_user: dict[str, list[Reminder]] = {}
        self.unsent_messages: list[UnsentMessage] = []
        self._tasks: set[asyncio.Task] = set()
        self._pruned_unjoined = False
        subscribe(self._user_changed)

    def _user_changed(self, change: UserChange):
        """The reminders of a Kick user stay theirs when their id becomes their Twitch one."""
        if not change.merged:
            return
        for reminder in list(self.active_reminders):
            if str(reminder.user_id) == str(change.old_id):
                self._remove_active_user(reminder)
                reminder.user_id = str(change.new_id)
                key = f"{reminder.channel_name}_{reminder.user_id}"
                self.active_reminders_user.setdefault(key, []).append(reminder)

    async def setup(self):
        await self.load_reminders_from_db()
        # Cogs are added before Twitch connects, so the channel list is unknown
        # here as a rule; the timer tries again until it is.
        await self._prune_unjoined()
        self._tasks.add(asyncio.create_task(self.timer_task()))
        self._tasks.add(asyncio.create_task(self.unsent_message_task()))

    async def stop(self):
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    # Channels and reminders in memory

    def _joined_channel_names(self) -> set[str] | None:
        """The channels reminders can be for, or ``None`` when that isn't known.

        Those chat was told to join, not ``room_cache``: the cache fills one room
        at a time while chat connects (and empties on a reconnect), so pruning
        against it could drop reminders for a town that just hadn't joined yet.
        The bot's towns count too, even one that has left Twitch: its reminders
        wait for a chat. Without Twitch nothing is dropped.
        """
        chat = self.g_ctx.twitch_chat
        join_target = getattr(chat, "_join_target", None)
        if not join_target:
            return None
        names = {name.lower() for name in join_target}
        manager = self.g_ctx.ravenfall_manager
        if manager is not None:
            names |= {channel.channel_name.lower() for channel in manager.channels}
        return names

    def _can_reach(self, message: UnsentMessage) -> bool:
        """Whether a message can be sent to its channel right now."""
        if message.platform == KICK:
            return self.g_ctx.kick is not None and self.g_ctx.kick.can_chat(message.channel_id)
        channel_name = message.channel_name
        chat = self.g_ctx.twitch_chat
        return (
            chat is not None and chat.is_ready and chat.is_connected()
            and chat.is_in_room(channel_name or "")
        )

    def _is_joined(self, channel_name: str) -> bool:
        joined = self._joined_channel_names()
        return joined is None or (channel_name or "").lower() in joined

    async def _prune_unjoined(self):
        """Drop reminders for channels the bot no longer sits in.

        Does nothing until the channel list is known; the timer calls it again.
        """
        if self._pruned_unjoined:
            return
        joined = self._joined_channel_names()
        if joined is None:
            return
        self._pruned_unjoined = True

        kept: list[Reminder] = []
        for reminder in self.active_reminders:
            if (reminder.channel_name or "").lower() in joined:
                kept.append(reminder)
                continue
            logger.info(
                "Dropping reminder %s for %s: the bot is not in that channel",
                reminder.id, reminder.channel_name,
            )
            await self.delete_reminder_from_db(reminder)
        if len(kept) == len(self.active_reminders):
            return

        heapq.heapify(kept)
        self.active_reminders = kept
        self.active_reminders_user.clear()
        for reminder in kept:
            key = f"{reminder.channel_name}_{reminder.user_id}"
            self.active_reminders_user.setdefault(key, []).append(reminder)

    def get_active_rem_user_key(self, ctx: CommandEvent) -> str:
        return f"{ctx.message.room_name}_{ctx.message.author_id}"

    def _add_active(self, reminder: Reminder):
        heapq.heappush(self.active_reminders, reminder)
        key = f"{reminder.channel_name}_{reminder.user_id}"
        self.active_reminders_user.setdefault(key, []).append(reminder)

    def _remove_active_user(self, reminder: Reminder):
        key = f"{reminder.channel_name}_{reminder.user_id}"
        reminders = self.active_reminders_user.get(key)
        if not reminders:
            return
        try:
            reminders.remove(reminder)
        except ValueError:
            return
        if not reminders:
            self.active_reminders_user.pop(key, None)

    # The database

    async def load_reminders_from_db(self):
        try:
            async with get_async_session() as session:
                result = await session.execute(select(models.Reminder))
                # Read the rows inside the session: they are expired once it closes.
                reminders = [Reminder.from_model_obj(row) for row in result.scalars().all()]
        except Exception:
            logger.error("Could not load reminders from the database", exc_info=True)
            return
        for reminder in reminders:
            self._add_active(reminder)

    async def save_reminder_to_db(self, reminder: Reminder):
        async with get_async_session() as session:
            reminder_obj = reminder.to_model_obj()
            session.add(reminder_obj)
            await session.flush()
            reminder.id = reminder_obj.id

    async def delete_reminder_from_db(self, reminder: Reminder = None, id: int = None):
        reminder_id = id
        if reminder is not None and reminder.id is not None:
            reminder_id = reminder.id
        if reminder_id is None:
            return
        try:
            async with get_async_session() as session:
                reminder_obj = await session.get(models.Reminder, reminder_id)
                if reminder_obj:
                    await session.delete(reminder_obj)
        except Exception:
            logger.error("Could not delete reminder %s", reminder_id, exc_info=True)

    # Sending

    async def _send_channel_message(self, message: UnsentMessage):
        if message.platform != KICK:
            await self.g_ctx.twitch_chat.send_message(message.channel_name, message.message_content)
            return
        result = await self.g_ctx.kick.send(message.channel_id, message.message_content)
        # One that may have been posted isn't sent again
        if not (result.ok or result.message_ids or result.status is SendStatus.UNKNOWN):
            raise RuntimeError(f"Kick didn't post it: {result.error}")

    async def _fire(self, reminder: Reminder):
        description = reminder.description or "Reminder!"
        duration = format_seconds(
            (reminder.end_time - reminder.start_time).total_seconds(),
            include_zero=False,
        )
        if reminder.platform == KICK:  # it has no /me
            message_text = f"@{reminder.user_name} ⏰ {description} ({duration})"
        else:
            message_text = f"/me @{reminder.user_name} dinkDonk {description} ({duration})"
        message = UnsentMessage(
            reminder.channel_name, reminder.id, message_text, reminder.channel_id, reminder.platform,
        )
        if not self._can_reach(message):
            # Kept in the database too, and sent once the channel can be reached
            logger.info("Holding reminder %s: no chat in %s right now", reminder.id, reminder.channel_name)
            self.unsent_messages.append(message)
            return
        if reminder.platform == KICK:
            # Kick takes one message at a time, so the other reminders don't wait for it
            task = asyncio.create_task(self._send_reminder(reminder, message))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        else:
            await self._send_reminder(reminder, message)

    async def _send_reminder(self, reminder: Reminder, message: UnsentMessage):
        try:
            await self._send_channel_message(message)
        except Exception as e:
            logger.error(
                "Failed to send a reminder message. Channel: %s/%s. Exception: %s",
                reminder.channel_name, reminder.channel_id, e,
            )
            self.unsent_messages.append(message)
        else:
            await self.delete_reminder_from_db(reminder)

    async def _tick(self, now: datetime | None = None):
        """Fire every reminder that is due, earliest first."""
        now = now or datetime.now()
        while self.active_reminders and now > self.active_reminders[0].end_time:
            reminder = heapq.heappop(self.active_reminders)
            self._remove_active_user(reminder)
            await self._fire(reminder)

    async def _retry_unsent(self):
        for message in self.unsent_messages[:]:
            if not self._is_joined(message.channel_name):
                logger.warning(
                    "Dropping a reminder for %s: the bot is not in that channel",
                    message.channel_name,
                )
                self.unsent_messages.remove(message)
                await self.delete_reminder_from_db(id=message.reminder_id)
                continue
            if not self._can_reach(message):
                continue
            try:
                await self._send_channel_message(message)
            except Exception as e:
                logger.warning(
                    "Could not resend a reminder for channel %s: %s",
                    message.channel_name, e,
                )
                continue
            self.unsent_messages.remove(message)
            await self.delete_reminder_from_db(id=message.reminder_id)

    async def timer_task(self):
        while True:
            try:
                await self._prune_unjoined()
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("Reminder timer failed", exc_info=True)
            await asyncio.sleep(TIMER_INTERVAL)

    async def unsent_message_task(self):
        while True:
            try:
                await self._retry_unsent()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("Reminder resend failed", exc_info=True)
            await asyncio.sleep(UNSENT_RETRY_INTERVAL)

    # Commands

    @command(name="remind", aliases=["rem", "r"])
    @cooldown(2, 3)
    async def remind(self, ctx: CommandEvent, duration: str = "", description: str = ""):
        """Set a reminder that pings you in this channel after a duration.

        Args:
            duration: Time until the reminder fires — bare number in minutes, or with units (e.g. `90`, `1h2m`, `1:04`, `55s`; minimum 10s).
            description: Optional reminder note (truncated to 50 characters).
        """
        if not duration:
            await ctx.message.send("Enter a duration.", me=True)
            return
        description = truncate_sentence(description, DESCRIPTION_LIMIT)

        seconds = parse_time(duration)
        if seconds <= 0:
            await ctx.message.send("uuh Invalid duration.", me=True)
            return
        if seconds < MIN_REMINDER_SECONDS:
            await ctx.message.send("uuh Duration must be 10 seconds or longer.", me=True)
            return

        now = datetime.now()
        reminder = Reminder(
            user_name=ctx.message.author_login,
            user_id=ctx.message.author_id,
            channel_name=ctx.message.room_name,
            channel_id=ctx.message.room_id,
            description=description,
            start_time=now,
            end_time=now + timedelta(seconds=seconds),
            platform=chat_platform(ctx.message),
        )

        await self.save_reminder_to_db(reminder)
        self._add_active(reminder)

        timeout = format_seconds(seconds, TimeSize.LONG, include_zero=False)
        if description:
            await ctx.message.send(
                f'Will remind you about "{description}" in {timeout}.', me=True
            )
        else:
            await ctx.message.send(f"Will remind you in {timeout}.", me=True)

    @command(
        name="remind status",
        aliases=[
            "remind list",
            "rem status",
            "rem list",
            "r status",
            "r list",
        ],
    )
    async def status(self, ctx: CommandEvent):
        """List your pending reminders in this channel."""
        key = self.get_active_rem_user_key(ctx)
        user_reminders = self.active_reminders_user.get(key)
        if not user_reminders:
            await ctx.message.send("You have no reminders in this channel.", me=True)
            return

        reminders = []
        now = datetime.now()
        for reminder in user_reminders:
            time_left = format_timedelta(reminder.end_time - now)
            name = reminder.description or "reminder"
            reminders.append(f"{name} in {time_left}")
        await ctx.message.send(
            f"You have {pl(len(user_reminders), 'active reminder')} in this channel: "
            f"{strjoin(', ', *reminders, before_end=' and ')}.",
            me=True,
        )
