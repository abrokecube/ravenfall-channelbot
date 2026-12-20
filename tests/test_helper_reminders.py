"""Run with: python -m unittest tests.test_helper_reminders

The `remind` command ported from ravenhelper-bot: parsing the duration,
saving a reminder, listing it, firing it, and keeping it across a restart.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot.cogs.helper import reminders as reminders_module
from bot.cogs.helper.reminders import ReminderCog
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import Dispatcher, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import MessageEvent
from bot.commands.global_context import GlobalContext
from database.models import Base, Reminder as ReminderModel
from tests.async_case import AsyncTestCase

# `process_event` replaces the event with a copy, so the reply has to be
# recorded somewhere that outlives the original object.
SENT: list[tuple[str, dict]] = []


class RecordingMessage(MessageEvent):
    async def send(self, text, **kwargs):
        SENT.append((text, kwargs))

    async def reply(self, text, **kwargs):
        SENT.append((text, kwargs))


def make_message(text: str, user: str = "viewer", room: str = "town1") -> MessageEvent:
    return RecordingMessage(
        data={},
        text=text,
        id="msg-1",
        author_login=user,
        author_name=user,
        author_id=f"id-{user}",
        author_roles={UserRole.USER},
        room_name=room,
        room_id=f"room-{room}",
        room_capabilities=None,
        bot_user_login="bot",
        bot_user_name="bot",
        bot_user_id="bot",
    )


class FakeChat:
    """Just enough of twitchAPI's Chat: the channels to join, the joined rooms
    and sending by name. ``rooms`` are the configured channels; ``joined``
    defaults to all of them."""

    def __init__(self, rooms=("town1",), fail=False, joined=None):
        self._join_target = [name.lower() for name in rooms]
        joined = rooms if joined is None else joined
        self.room_cache = {name: SimpleNamespace(name=name) for name in joined}
        self.sent: list[tuple[str, str]] = []
        self.fail = fail

    is_ready = True

    def is_connected(self):
        return True

    def is_in_room(self, name):
        return name.lower() in self.room_cache

    async def send_message(self, room, text, reply_id=None):
        if self.fail:
            raise RuntimeError("chat is down")
        self.sent.append((room, text))


class ReminderTestCase(AsyncTestCase):
    async def asyncSetUp(self):
        SENT.clear()
        self.engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(self.engine) as session:
                try:
                    yield session
                    await session.commit()
                except BaseException:
                    await session.rollback()
                    raise

        self.session_factory = session_factory
        self.patch = mock.patch.object(
            reminders_module, "get_async_session", session_factory
        )
        self.patch.start()

        self.chat = FakeChat()
        self.global_ctx = GlobalContext()
        self.global_ctx.twitch_chat = self.chat
        self.event_manager = EventManager(self.global_ctx)
        self.bot_dispatcher = CommandDispatcher(prefix="!", dispatcher_id=Dispatcher.Command)
        self.helper_dispatcher = CommandDispatcher(
            prefix="?", dispatcher_id=Dispatcher.HelperCommand
        )
        self.event_manager.add_dispatcher(self.bot_dispatcher)
        self.event_manager.add_dispatcher(self.helper_dispatcher)

    async def asyncTearDown(self):
        if "ReminderCog" in self.event_manager.cogs:
            await self.event_manager.remove_cog(ReminderCog)
        self.patch.stop()
        await self.engine.dispose()

    async def start_cog(self) -> ReminderCog:
        # The @cooldown object lives on the function, so it is shared by every
        # cog instance in the process and would carry over between tests.
        ReminderCog.remind._listener_cooldown._windows.clear()
        await self.event_manager.add_cog(ReminderCog)
        return self.event_manager.cogs["ReminderCog"]

    async def run_command(self, text: str, user: str = "viewer", room: str = "town1"):
        await self.event_manager.process_event(make_message(text, user=user, room=room))

    async def rows(self) -> list[SimpleNamespace]:
        """The saved rows, copied out before the session closes."""
        async with self.session_factory() as session:
            result = await session.execute(select(ReminderModel))
            return [
                SimpleNamespace(
                    id=row.id,
                    description=row.description,
                    start_time=row.start_time,
                    end_time=row.end_time,
                    user_id=row.user_id,
                    user_name=row.user_name,
                    channel_id=row.channel_id,
                    channel_name=row.channel_name,
                )
                for row in result.scalars().all()
            ]


class ReminderParsing(ReminderTestCase):
    """Bad durations reply with the helper's wording and save nothing."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cog = await self.start_cog()

    async def test_missing_duration(self):
        await self.run_command("!remind")
        self.assertEqual(SENT, [("Enter a duration.", {"me": True})])
        self.assertEqual(await self.rows(), [])

    async def test_unparseable_duration(self):
        await self.run_command("!remind soon please")
        self.assertEqual(SENT, [("uuh Invalid duration.", {"me": True})])
        self.assertEqual(await self.rows(), [])

    async def test_too_short_duration(self):
        await self.run_command("!remind 5s quick")
        self.assertEqual(
            SENT, [("uuh Duration must be 10 seconds or longer.", {"me": True})]
        )
        self.assertEqual(await self.rows(), [])

    async def test_bare_number_is_minutes(self):
        await self.run_command("!remind 5 water the plants")
        self.assertEqual(
            SENT,
            [('Will remind you about "water the plants" in 5 minutes.', {"me": True})],
        )
        [row] = await self.rows()
        self.assertEqual(row.description, "water the plants")
        self.assertAlmostEqual(
            (row.end_time - row.start_time).total_seconds(), 300, delta=1
        )

    async def test_description_defaults_to_empty(self):
        await self.run_command("?remind 1h")
        self.assertEqual(SENT, [("Will remind you in 1 hour.", {"me": True})])
        [row] = await self.rows()
        self.assertEqual(row.description, "")

    async def test_prefixes(self):
        for prefix in ("!", "?"):
            SENT.clear()
            await self.run_command(f"{prefix}remind 2m test")
            self.assertEqual(len(SENT), 1)
        self.assertEqual(len(await self.rows()), 2)

    async def test_aliases(self):
        for alias in ("rem", "r"):
            SENT.clear()
            await self.run_command(f"!{alias} 2m test")
            self.assertEqual(len(SENT), 1)
        self.assertEqual(len(await self.rows()), 2)


class ReminderStatus(ReminderTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cog = await self.start_cog()

    async def test_no_reminders(self):
        await self.run_command("!remind status")
        self.assertEqual(
            SENT, [("You have no reminders in this channel.", {"me": True})]
        )

    async def test_lists_by_name_and_time_left(self):
        await self.run_command("!remind 30 drink water")
        await self.run_command("!remind 1h check the oven")
        await self.run_command("!remind list")
        [text, kwargs] = SENT[-1][0], SENT[-1][1]
        self.assertEqual(kwargs, {"me": True})
        self.assertIn("2 active reminders", text)
        self.assertIn("drink water in", text)
        self.assertIn("check the oven in", text)
        self.assertIn(" and ", text)

    async def test_status_is_per_user_and_channel(self):
        await self.run_command("!remind 30 mine", user="alice")
        SENT.clear()
        await self.run_command("?remind status", user="bob")
        self.assertEqual(
            SENT, [("You have no reminders in this channel.", {"me": True})]
        )
        SENT.clear()
        await self.run_command("!remind status", user="alice", room="town2")
        self.assertEqual(
            SENT, [("You have no reminders in this channel.", {"me": True})]
        )
        SENT.clear()
        await self.run_command("!remind status", user="alice")
        self.assertIn("mine in", SENT[-1][0])


class ReminderFiring(ReminderTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cog = await self.start_cog()

    async def expire(self, reminder, seconds=1):
        """Move a reminder into the past, keeping its duration."""
        duration = reminder.end_time - reminder.start_time
        reminder.end_time = datetime.now() - timedelta(seconds=seconds)
        reminder.start_time = reminder.end_time - duration

    async def test_due_reminder_posts_and_is_deleted(self):
        await self.run_command("!remind 90 water the plants")
        self.assertEqual(len(await self.rows()), 1)

        # Move the reminder into the past rather than waiting.
        await self.expire(self.cog.active_reminders[0])
        await self.cog._tick()

        self.assertEqual(len(self.cog.active_reminders), 0)
        self.assertEqual(self.cog.active_reminders_user, {})
        self.assertEqual(
            self.chat.sent,
            [("town1", "/me @viewer dinkDonk water the plants (1h30m)")],
        )
        self.assertEqual(await self.rows(), [])

    async def test_future_reminder_is_kept(self):
        await self.run_command("!remind 90 later")
        await self.cog._tick()
        self.assertEqual(self.chat.sent, [])
        self.assertEqual(len(self.cog.active_reminders), 1)

    async def test_earliest_fires_first(self):
        await self.run_command("!remind 20 late")
        await self.run_command("!remind 10 early")
        for reminder in self.cog.active_reminders:
            if reminder.description == "early":
                await self.expire(reminder)
        await self.cog._tick()
        self.assertEqual(len(self.chat.sent), 1)
        self.assertIn("early", self.chat.sent[0][1])
        self.assertEqual(len(self.cog.active_reminders), 1)
        self.assertEqual(
            [r.description for r in self.cog.active_reminders], ["late"]
        )

    async def test_failed_send_is_retried_then_deleted(self):
        await self.run_command("!remind 90 retry me")
        self.assertEqual(len(await self.rows()), 1)
        self.chat.fail = True

        await self.expire(self.cog.active_reminders[0])
        await self.cog._tick()

        self.assertEqual(len(self.cog.unsent_messages), 1)
        self.assertEqual(len(await self.rows()), 1)

        self.chat.fail = False
        await self.cog._retry_unsent()
        self.assertEqual(self.cog.unsent_messages, [])
        self.assertEqual(
            self.chat.sent[0][1], "/me @viewer dinkDonk retry me (1h30m)"
        )
        self.assertEqual(await self.rows(), [])

    async def test_due_reminder_waits_for_a_chat(self):
        """Without Twitch, or in a town that isn't in chat, it's kept and the log stays quiet."""
        await self.run_command("!remind 90 hold me")
        for chat in (None, FakeChat(rooms=("town1",), joined=())):
            self.global_ctx.twitch_chat = chat
            self.cog._pruned_unjoined = False
            with self.assertNoLogs(reminders_module.logger, "WARNING"):
                if self.cog.active_reminders:
                    await self.expire(self.cog.active_reminders[0])
                await self.cog._tick()
                await self.cog._prune_unjoined()
                await self.cog._retry_unsent()
            self.assertEqual(len(self.cog.unsent_messages), 1)
            self.assertEqual(len(await self.rows()), 1)

        self.global_ctx.twitch_chat = chat = FakeChat()
        await self.cog._retry_unsent()
        self.assertIn("hold me", chat.sent[0][1])
        self.assertEqual(await self.rows(), [])

    async def test_reminders_of_a_town_that_left_twitch_are_kept(self):
        await self.run_command("!remind 90 kick town", room="kicker")
        self.global_ctx.ravenfall_manager = SimpleNamespace(channels=[SimpleNamespace(channel_name="kicker")])
        self.cog._pruned_unjoined = False
        await self.cog._prune_unjoined()
        await self.expire(self.cog.active_reminders[0])
        await self.cog._tick()
        await self.cog._retry_unsent()
        self.assertEqual(len(self.cog.unsent_messages), 1)
        self.assertEqual(len(await self.rows()), 1)

    async def test_the_timer_task_fires_a_due_reminder(self):
        """The setup task, not just `_tick`, sends and exits cleanly."""
        await self.run_command("!remind 30 soon")
        await self.expire(self.cog.active_reminders[0])
        assert self.cog._tasks
        await self.cog.stop()
        task = asyncio.create_task(self.cog.timer_task())
        self.cog._tasks.add(task)
        # Give the loop one turn at the 0.25 s sleep.
        await asyncio.sleep(0.3)
        self.assertTrue(any("soon" in text for _, text in self.chat.sent))


class ReminderPersistence(ReminderTestCase):
    async def expire(self, reminder, seconds=1):
        duration = reminder.end_time - reminder.start_time
        reminder.end_time = datetime.now() - timedelta(seconds=seconds)
        reminder.start_time = reminder.end_time - duration

    async def test_pending_reminders_are_loaded_on_setup(self):
        await self.start_cog()
        await self.run_command("!remind 30 persist me")
        [saved] = await self.rows()
        await self.event_manager.remove_cog(ReminderCog)

        second = await self.start_cog()
        self.assertEqual(len(second.active_reminders), 1)
        loaded = second.active_reminders[0]
        self.assertEqual(loaded.description, "persist me")
        self.assertEqual(loaded.id, saved.id)
        self.assertIn("town1_id-viewer", second.active_reminders_user)

        # It still fires after the reload.
        await self.expire(loaded)
        await second._tick()
        self.assertEqual(
            self.chat.sent[0][1], "/me @viewer dinkDonk persist me (30m)"
        )
        self.assertEqual(await self.rows(), [])

    async def test_reminders_for_channels_the_bot_left_are_dropped(self):
        await self.start_cog()
        await self.run_command("!remind 30 still here", room="town1")
        await self.run_command("!remind 30 gone", room="oldtown")
        self.assertEqual(len(await self.rows()), 2)
        await self.event_manager.remove_cog(ReminderCog)

        # The bot is now only in town1, so oldtown's reminder is dropped.
        self.global_ctx.twitch_chat = FakeChat(rooms=("town1",))
        second = await self.start_cog()
        self.assertEqual(
            [r.description for r in second.active_reminders], ["still here"]
        )
        remaining = await self.rows()
        self.assertEqual([r.description for r in remaining], ["still here"])

    async def test_channels_are_pruned_once_the_channel_list_is_known(self):
        """Cogs are added before Twitch connects, so setup often sees no rooms."""
        await self.start_cog()
        await self.run_command("!remind 30 gone", room="oldtown")
        await self.run_command("!remind 30 still here", room="town1")
        self.assertEqual(len(await self.rows()), 2)
        await self.event_manager.remove_cog(ReminderCog)

        # At setup the chat has no rooms yet, so nothing is dropped.
        self.global_ctx.twitch_chat = FakeChat(rooms=())
        second = await self.start_cog()
        self.assertEqual(len(second.active_reminders), 2)

        # The first timer tick, once the bot has joined town1, prunes oldtown.
        self.global_ctx.twitch_chat = FakeChat(rooms=("town1",))
        await second._prune_unjoined()
        self.assertEqual(
            [r.description for r in second.active_reminders], ["still here"]
        )
        self.assertEqual(
            [r.description for r in await self.rows()], ["still here"]
        )
        # Only once: a later tick doesn't redo the work.
        await second._prune_unjoined()
        self.assertEqual(len(second.active_reminders), 1)

    async def test_a_town_still_joining_keeps_its_reminders(self):
        """room_cache fills one room at a time; pruning goes by the configured list."""
        await self.start_cog()
        await self.run_command("!remind 30 town2 reminder", room="town2")
        await self.event_manager.remove_cog(ReminderCog)

        self.global_ctx.twitch_chat = FakeChat(rooms=("town1", "town2"), joined=("town1",))
        second = await self.start_cog()
        self.assertEqual(
            [r.description for r in second.active_reminders], ["town2 reminder"]
        )
        self.assertEqual(
            [r.description for r in await self.rows()], ["town2 reminder"]
        )

    async def test_a_broken_database_does_not_stop_setup(self):
        broken = mock.patch.object(
            reminders_module, "get_async_session", mock.MagicMock(side_effect=RuntimeError)
        )
        broken.start()
        self.addCleanup(broken.stop)
        cog = await self.start_cog()
        self.assertEqual(cog.active_reminders, [])
        # The timer tasks still start, so a later reminder can fire.
        self.assertEqual(len(cog._tasks), 2)
