"""Kick chat as events for the commands (`KickEventSource`)."""

from __future__ import annotations

import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from bot.commands.enums import EventCategory, EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.event_sources import KickEventSource
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import Dispatcher
from bot.commands.global_context import GlobalContext
from bot.kick.messages import IncomingMessage, PlatformId
from database.models import User
from tests.test_channel_bugfixes import set_env
from tests.test_identity import CHAR, KICK_USER, TWITCH_ID, DBCase

ADMIN, STREAMER, MOD = UserRole.BOT_ADMINISTRATOR, UserRole.ADMINISTRATOR, UserRole.MODERATOR


def incoming(text="hi", sender="55", name="Someone", message_id="m1", **values) -> IncomingMessage:
    return IncomingMessage(**{
        "platform": "kick", "message_id": message_id, "channel_id": "1", "town": "town",
        "sender_id": PlatformId("kick", sender), "username": name.lower(), "display_name": name, "color": "#ffffff",
        "badges": (), "is_broadcaster": False, "is_moderator": False, "is_vip": False, "is_subscriber": False,
        "text": text, "raw_text": text, "sent_at": datetime.now(timezone.utc) + timedelta(seconds=1), **values,
    })


class KickEvents(DBCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        set_env(self, OWNER_TWITCH_ID="1", OWNER_KICK_ID="2", BOT_USER_ID="3", KICK_BOT_USER_ID="4")
        self.events = []
        self.kick = SimpleNamespace(bot_kick_id="4", bot_name="@TheBot")
        self.source = KickEventSource(self.kick, self.identities, lambda: ["!", "?"])
        self.source.event_processor_callback = self.heard

    async def heard(self, event):
        self.events.append(event)

    async def roles(self, **values):
        self.events.clear()
        await self.source.on_message(incoming(**values))
        return self.events[0].author_roles - {UserRole.USER}

    async def test_the_event(self):
        await self.source.on_message(incoming("!where", message_id="abc"))
        event, = self.events
        self.assertEqual((event.platform, event.text, event.id), (EventSource.Kick, "!where", "abc"))
        self.assertEqual((event.author_login, event.author_name, event.author_id), ("someone", "Someone", "-55"))
        self.assertEqual((event.room_name, event.room_id), ("town", "1"))
        self.assertEqual((event.bot_user_id, event.bot_user_login, event.bot_user_name), ("-4", "@thebot", "@TheBot"))
        self.assertIs(event.kick, self.kick)
        self.assertEqual(event.author_roles, {UserRole.USER})

    async def test_a_linked_chatter_is_their_twitch_self(self):
        await self.see()
        await self.link()
        for text in ("!credits", "hello"):
            await self.source.on_message(incoming(text))
        self.assertEqual([e.author_id for e in self.events], [str(TWITCH_ID)] * 2)

    async def test_roles_go_by_id_never_by_name(self):
        self.assertEqual(await self.roles(sender="2"), {ADMIN})
        # The owner's and the bot's Twitch ids are somebody else on Kick, and so is a name
        for sender, name in (("1", "x"), ("3", "y"), ("66", "owner"), ("67", "town"), ("68", "@Ravenfall")):
            self.assertEqual(await self.roles(sender=sender, name=name), set(), name)
        self.assertEqual(await self.roles(is_broadcaster=True), {STREAMER})
        self.assertEqual(await self.roles(is_moderator=True), {MOD})
        self.assertEqual(await self.roles(is_vip=True, badges=("staff", "vip", "admin")), set())

    async def test_a_kick_id_equal_to_the_owners_twitch_id(self):
        await self.add(User(twitch_id=1, name="owner"))
        await self.source.on_message(incoming("!restart", sender="1", name="owner"))
        self.assertEqual((self.events[0].author_id, self.events[0].author_roles), ("-1", {UserRole.USER}))

    async def test_ravennest_is_asked_for_commands_only(self):
        await self.see(login="someone", display_name="Someone", color="#ffffff")
        await self.link()
        self.nest.asked.clear()
        with mock.patch.object(self.identities, "_due", return_value=True):
            for n in range(5):
                await self.source.on_message(incoming("just chatting", message_id=str(n)))
            self.assertEqual(self.nest.asked, [])
            await self.source.on_message(incoming("?credits"))
        self.assertEqual(len(self.nest.asked), 1)

    async def test_nobody_known_means_no_command(self):
        with (
            mock.patch.object(self.identities, "resolve", side_effect=RuntimeError("database")),
            self.assertLogs("bot.commands.event_sources", "ERROR"),
        ):
            await self.source.on_message(incoming("!gamble all"))
            await self.source.on_message(incoming("hi", sender="0"))
        self.assertEqual((self.events, self.source._turns), ([], {}))

    async def test_a_command_from_before_the_restart(self):
        old = datetime.fromtimestamp(time.time() - 5, timezone.utc)
        await self.source.on_message(incoming("!gamble 5", sent_at=old))
        self.assertEqual(self.events, [])
        await self.source.on_message(incoming("hello", sent_at=old))
        self.assertEqual(len(self.events), 1)

    async def test_the_order_of_one_chatter_and_a_slow_other(self):
        gate = asyncio.Event()
        resolve = self.identities.resolve

        async def slow(kick, **names):
            if kick == KICK_USER and names["login"] == "someone":
                await gate.wait()
            return await resolve(kick, **names)

        with mock.patch.object(self.identities, "resolve", slow):
            first = [asyncio.create_task(self.source.on_message(incoming(f"!{n}", message_id=str(n)))) for n in range(3)]
            await self.source.on_message(incoming("!other", sender="66", name="Other"))
            self.assertEqual([e.text for e in self.events], ["!other"])
            gate.set()
            await asyncio.gather(*first)
        self.assertEqual([e.text for e in self.events], ["!other", "!0", "!1", "!2"])
        self.assertEqual(self.source._turns, {})

    async def test_a_slow_command_does_not_hold_up_the_next(self):
        gate = asyncio.Event()

        async def handle(event):
            if event.text == "!slow":
                await gate.wait()
            self.events.append(event)

        self.source.event_processor_callback = handle
        slow = asyncio.create_task(self.source.on_message(incoming("!slow")))
        await asyncio.wait_for(self.source.on_message(incoming("!fast", message_id="m2")), 2)
        self.assertEqual([e.text for e in self.events], ["!fast"])
        gate.set()
        await slow

    async def test_the_bots_and_ravenbots_messages_run_nothing(self):
        manager = EventManager(GlobalContext())
        commands = CommandDispatcher(prefix="!", dispatcher_id=Dispatcher.Command)
        manager.add_dispatcher(commands)
        manager.add_event_source(self.source)
        run = commands.dispatch = mock.AsyncMock()
        others = manager.dispatchers[Dispatcher.Generic].dispatch = mock.AsyncMock()
        for flag in ("is_own", "is_ravenbot"):
            for text in ("!town mining", "?rs", " \u034f!town mining"):
                await self.source.on_message(incoming(text, **{flag: True}))
            others.assert_not_awaited()
            await self.source.on_message(incoming("You're on Kyo.", **{flag: True}))
            run.assert_not_awaited()
            others.assert_awaited_once()  # the chat log has them, as on Twitch
            self.assertNotIn(EventCategory.Message, others.await_args.args[1].categories)
            others.reset_mock()
        self.assertIsNone(self.identities.known(KICK_USER), "a bot isn't a user")
        await self.source.on_message(incoming("!town mining"))
        run.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
