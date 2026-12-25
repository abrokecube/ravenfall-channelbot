"""The bot's Kick connection: received chat, subscriptions and start to stop (bot/kick/)."""

from __future__ import annotations

import asyncio
import copy
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from bot import sitepush
from bot.kick import connection as connection_module, sending
from bot.kick.auth import AppToken
from bot.kick.connection import KickConnection, kick_channels
from bot.kick.messages import PlatformId, parse_chat, readable
from bot.kick.receiver import KickReceiver
from bot.kick.sending import SendStatus
from bot.kick.subscriptions import Subscriptions
from tests.async_case import AsyncTestCase
from tests.fake_kick import APP_TOKEN, KickCase, kick_channel, kick_settings, until

CHAT = "chat.message.sent"
REDEEM = "channel.reward.redemption.updated"
# From the docs, with a sender of our own
MESSAGE = {
    "message_id": "msg-1",
    "replies_to": {
        "message_id": "msg-0", "content": "parent [emote:1:Pog]",
        "sender": {"user_id": 12345, "username": "Parent", "identity": None},
    },
    "broadcaster": {"user_id": 100, "username": "Town", "channel_slug": "town", "identity": None},
    "sender": {
        "is_anonymous": False, "user_id": 555, "username": "Some_User", "channel_slug": "some-user",
        "identity": {"username_color": "#FF5733", "badges": [
            {"text": "Moderator", "type": "moderator"}, {"text": "Subscriber", "type": "subscriber", "count": 3},
        ]},
    },
    "content": "Hello [emote:4148074:HYPERCLAP] [emote:37226:KEKW]",
    "emotes": [], "created_at": "2025-01-14T16:08:06Z",
}


def message(**changes) -> dict:
    payload = copy.deepcopy(MESSAGE)
    payload["created_at"] = datetime.now(timezone.utc).isoformat()
    sender = changes.pop("sender", {})
    payload.update(changes)
    payload["sender"].update(sender)
    return payload


def parse(payload: dict, **values):
    return parse_chat(payload, **{
        "channel_id": "1", "town": "town", "bot_user_id": "900", "ravenbot_username": "@Ravenfall",
        "ravenbot_user_id": None, "received_at": 0.0, **values,
    })


class Messages(unittest.TestCase):
    def test_fields(self):
        m = parse(MESSAGE)
        self.assertEqual((m.platform, m.message_id, m.channel_id, m.town), ("kick", "msg-1", "1", "town"))
        self.assertEqual((m.username, m.display_name, m.color), ("some_user", "Some_User", "#FF5733"))
        self.assertEqual((m.is_broadcaster, m.is_moderator, m.is_vip, m.is_subscriber), (False, True, False, True))
        self.assertEqual(m.text, "Hello HYPERCLAP KEKW")
        self.assertEqual(m.raw_text, MESSAGE["content"])
        self.assertEqual(m.sent_at, datetime(2025, 1, 14, 16, 8, 6, tzinfo=timezone.utc))
        self.assertEqual((m.reply.message_id, m.reply.username, m.reply.text), ("msg-0", "parent", "parent Pog"))
        self.assertEqual(m.reply.sender_id, PlatformId("kick", "12345"))
        self.assertFalse(m.is_own or m.is_ravenbot)

    def test_ids_are_not_twitch_ids(self):
        sender_id = parse(MESSAGE).sender_id
        self.assertEqual(str(sender_id), "kick:555")
        self.assertNotEqual(sender_id, "555")
        self.assertNotIn(sender_id, {"555", 555})
        with self.assertRaises(TypeError):
            int(sender_id)
        self.assertNotEqual(sender_id, PlatformId("twitch", "555"))

    def test_emotes(self):
        for text, expected in (
            ("[emote:1:A][emote:2:B]", "A B"), ("x[emote:1:A]y", "x A y"), ("!cmd [emote:1:A]", "!cmd A"),
            ("[emote:x:A] [emote", "[emote:x:A] [emote"), ("plain  text", "plain  text"), ("", ""),
        ):
            self.assertEqual(readable(text), expected)

    def test_the_official_bot_keeps_its_at(self):
        for name, expected in (("@Ravenfall", True), ("@RAVENFALL", True), ("Ravenfall", False), ("@Ravenfall2", False), ("", False)):
            self.assertEqual(parse(message(sender={"username": name})).is_ravenbot, expected, name)
        self.assertFalse(parse(message(sender={"username": ""}), ravenbot_username="").is_ravenbot)
        # The id settles it once it's known
        self.assertFalse(parse(message(sender={"username": "@Ravenfall"}), ravenbot_user_id="777").is_ravenbot)
        self.assertTrue(parse(message(sender={"user_id": 777}), ravenbot_user_id="777").is_ravenbot)

    def test_own_and_broadcaster(self):
        self.assertTrue(parse(message(sender={"user_id": 900})).is_own)
        self.assertFalse(parse(message(), bot_user_id=None).is_own)
        self.assertTrue(parse(message(sender={"user_id": 100})).is_broadcaster)

    def test_missing_parts(self):
        self.assertIsNone(parse({}))
        self.assertIsNone(parse(message(sender={"user_id": None})))
        self.assertIsNone(parse(message(message_id=None)))
        m = parse({"message_id": "m", "sender": {"user_id": 5, "identity": None}, "replies_to": None})
        self.assertEqual((m.text, m.username, m.badges, m.reply), ("", "", (), None))


class Receiving(AsyncTestCase):
    async def asyncSetUp(self):
        self.receiver = KickReceiver(kick_settings())
        self.receiver.set_towns([kick_channel()])
        self.addAsyncCleanup(self.receiver.stop)
        self.heard: list = []

    def line(self, event_id: str = "e1", kind: str = CHAT, payload=None, at=None) -> dict:
        return {"type": "event", "source": "kick", "id": event_id, "kind": kind, "version": "1",
                "at": time.time() if at is None else at, "payload": message() if payload is None else payload}

    async def test_logged_without_listeners(self):
        with self.assertLogs("bot.kick.receiver", "INFO") as logs:
            self.assertTrue(await self.receiver.handle(self.line()))
        self.assertIn("[town] Some_User: Hello HYPERCLAP KEKW", logs.output[0])

    async def test_each_message_once(self):
        remove = self.receiver.add_listener(self.heard.append)
        await self.receiver.handle(self.line("e1"))
        await self.receiver.handle(self.line("e1"))
        await self.receiver.handle(self.line("e2"))  # another subscription, the same message
        await asyncio.sleep(0)
        self.assertEqual([m.message_id for m in self.heard], ["msg-1"])
        remove()
        remove()
        await self.receiver.handle(self.line("e3", payload=message(message_id="msg-2")))
        await asyncio.sleep(0)
        self.assertEqual(len(self.heard), 1)

    async def test_old_chat(self):
        self.receiver.add_listener(self.heard.append)
        with self.assertLogs("bot.kick.receiver", "WARNING"):
            self.assertTrue(await self.receiver.handle(self.line(at=time.time() - 120)))
        await asyncio.sleep(0)
        self.assertEqual(self.heard, [])

    async def test_a_failing_or_slow_listener_leaves_the_others(self):
        async def slow(_message):
            await asyncio.Event().wait()

        async def broken(_message):
            raise ValueError("no")

        for listener in (slow, broken, self.heard.append):
            self.receiver.add_listener(listener)
        with self.assertLogs("bot.kick.receiver", "ERROR"):
            await self.receiver.handle(self.line("e1"))
            await self.receiver.handle(self.line("e2", payload=message(message_id="msg-2")))
            await asyncio.sleep(0.01)
        self.assertEqual([m.message_id for m in self.heard], ["msg-1", "msg-2"])

    async def test_own_messages_without_the_bots_id(self):
        self.receiver.settings = kick_settings(kick_bot_user_id=None)
        self.receiver.add_listener(self.heard.append)
        self.receiver.sent("msg-1")
        await self.receiver.handle(self.line())
        await asyncio.sleep(0)
        self.assertTrue(self.heard[0].is_own)

    async def test_the_setting_is_another_account_than_kick_posts_from(self):
        """Kick posts from the app's own @ account, whose id people don't know. The log has to say it."""
        self.receiver.add_listener(self.heard.append)
        posting = self.receiver.is_posting = mock.Mock(return_value=False)
        for number, told_first in enumerate((True, False)):
            with self.subTest(told_first):
                self.receiver.own_kick_id = "900"
                self.heard.clear()
                posting.return_value = not told_first  # it came back before Kick's answer to the post
                first, second = f"own-{number}", f"later-{number}"
                with self.assertLogs("bot.kick.receiver", "WARNING") as logs:
                    if told_first:
                        self.receiver.sent(first)
                    await self.receiver.handle(self.line(first, payload=message(message_id=first)))
                    if not told_first:
                        self.receiver.sent(first)
                self.assertIn("Kick user 555, but KICK_BOT_USER_ID is 900", logs.output[0])
                self.assertIn("KICK_BOT_USER_ID=555", logs.output[0])
                posting.return_value = False
                with self.assertNoLogs("bot.kick.receiver", "WARNING"):
                    await self.receiver.handle(self.line(second, payload=message(message_id=second)))
                    # Who the setting named is a person after all
                    other = message(message_id=f"x-{number}", sender={"user_id": 900})
                    await self.receiver.handle(self.line(f"x-{number}", payload=other))
                await asyncio.sleep(0)
                self.assertEqual([m.is_own for m in self.heard], [True, True, False])

    async def test_the_log_has_the_id_of_the_bots_account(self):
        with self.assertLogs("bot.kick.receiver", "INFO") as logs:
            await self.receiver.handle(self.line(payload=message(sender={"user_id": 900})))
        self.assertIn("(the bot, 900)", logs.output[0])
        self.assertEqual(self.receiver.own_name, "Some_User")
        self.assertTrue(self.receiver.has_seen("msg-1"))
        self.assertFalse(self.receiver.has_seen("msg-9"))

    async def test_what_it_does_not_understand(self):
        with self.assertLogs("bot.kick.receiver", "WARNING"):
            self.assertTrue(await self.receiver.handle({"id": "x"}))
            self.assertTrue(await self.receiver.handle({**self.line(), "source": "other"}))
            self.assertTrue(await self.receiver.handle(self.line(payload={"broadcaster": {"user_id": 5}})))
            self.assertTrue(await self.receiver.handle(self.line("e2", payload=message(message_id=None))))

    async def test_other_events(self):
        old = time.time() - 5 * 3600
        payload = {"id": "r1", "status": "pending", "broadcaster": {"user_id": 100}}
        with self.assertLogs("bot.kick.receiver", "WARNING"):
            self.assertTrue(await self.receiver.handle(self.line("nobody", REDEEM, payload, old)))
        gate, fails = asyncio.Event(), [True]

        async def redeem(event):
            self.heard.append(event)
            await gate.wait()
            if fails.pop():
                raise ValueError("no")

        remove = self.receiver.add_event_listener(REDEEM, redeem)
        # Twice while it's being handled runs once
        both = [asyncio.create_task(self.receiver.handle(self.line("e1", REDEEM, payload, old))) for _ in range(2)]
        await asyncio.sleep(0.01)
        self.assertEqual(len(self.heard), 1)
        self.assertEqual((self.heard[0].kind, self.heard[0].channel_id, self.heard[0].town), (REDEEM, "1", "town"))
        with self.assertLogs("bot.kick.receiver", "ERROR"):
            gate.set()
            self.assertEqual(await asyncio.gather(*both), [False, False])
        fails.append(False)
        self.assertTrue(await self.receiver.handle(self.line("e1", REDEEM, payload, old)))
        self.assertTrue(await self.receiver.handle(self.line("e1", REDEEM, payload, old)))
        self.assertEqual(len(self.heard), 2)
        remove()


class Subscribing(KickCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.subscriptions = Subscriptions(self.api, AppToken(self.api))

    async def test_missing_then_there_then_repaired(self):
        self.kick.subscribed = [
            {"id": "x", "event": "channel.followed", "version": 1, "broadcaster_user_id": 100, "method": "webhook"},
            {"id": "y", "event": CHAT, "version": 1, "broadcaster_user_id": 200, "method": "webhook"},
        ]
        self.assertEqual(await self.subscriptions.ensure("100"), [CHAT])
        self.assertEqual(self.kick.called("subscribe"), [
            {"broadcaster_user_id": 100, "method": "webhook", "events": [{"name": CHAT, "version": 1}]},
        ])
        self.assertEqual(await self.subscriptions.ensure("100"), [])
        self.assertEqual(len(self.kick.subscribed), 3)  # the others are left alone
        del self.kick.subscribed[2]  # Kick ended it
        self.assertEqual(await self.subscriptions.ensure("100"), [CHAT])

    async def test_no_subscriptions_at_all(self):
        self.kick.answers["list"] = [(200, {"data": None, "message": "OK"})]
        self.assertEqual(await self.subscriptions.ensure("100"), [CHAT])

    async def test_refused_token_and_events(self):
        self.kick.answers["list"] = [(401, {})]
        await self.subscriptions.ensure("100")
        self.assertEqual(len(self.kick.called("client_credentials")), 2)
        self.kick.subscribed.clear()
        self.kick.answers["subscribe"] = [(200, {"data": [{"name": CHAT, "version": 1, "error": "limit"}]})]
        with self.assertRaisesRegex(Exception, "limit"):
            await self.subscriptions.ensure("100")


class Connection(KickCase):
    def connection(self, *channels, **settings) -> KickConnection:
        connection = KickConnection(list(channels) or [kick_channel()], kick_settings(**settings), api=self.api)
        self.addAsyncCleanup(connection.stop)
        self.addCleanup(sitepush.set_event_handler, None)
        return connection

    def test_channels(self):
        with self.assertLogs("bot.kick.connection", "WARNING") as logs:
            found = kick_channels([
                kick_channel("a", "1", "100"), kick_channel("b", "2", ""), kick_channel("c", "3", "100"),
                kick_channel("d", "4", "slug"), kick_channel("e", "5", "0100"),
                kick_channel("f", "6", "300", platforms=["twitch"]), kick_channel("g", "7", "400", platforms=["twitch", "kick"]),
            ])
        self.assertEqual([x.channel_name for x in found], ["a", "g"])
        self.assertEqual(len(logs.output), 4)

    async def test_off_or_set_up_wrong(self):
        connection = self.connection(kick_enabled=False)
        with self.assertNoLogs("bot.kick"):
            connection.start()
        await connection.stop()
        for settings, expected in (
            ({"kick_client_id": "", "kick_client_secret": ""}, "KICK_CLIENT_ID and KICK_CLIENT_SECRET"),
            ({"kick_redirect_uri": "https://example.com/x"}, "KICK_REDIRECT_URI"),
        ):
            connection = self.connection(**settings)
            with self.assertLogs("bot.kick", "ERROR") as logs:
                connection.start()
            self.assertIn(expected, logs.output[0])
            self.assertEqual(connection._tasks, [])
        self.assertEqual((await connection.send("1", "hi")).status, SendStatus.FAILED)
        connection = self.connection(kick_channel(kick_user_id=""))
        with self.assertLogs("bot.kick", "WARNING"):
            connection.start()
        self.assertEqual(connection._tasks, [])

    async def test_start_send_stop(self):
        await self.save()
        connection = self.connection()
        with self.assertLogs("bot.kick", "INFO"):
            connection.start()
            self.assertTrue(connection.has_town("1"))
            await until(lambda: self.kick.subscribed)
        self.assertEqual((await connection.send("1", "hello")).message_ids, ("m1",))
        self.assertIs((await connection.send("2", "hello")).status, SendStatus.FAILED)

        # From another thread, with a loop of its own and without
        results = []

        def other_thread():
            results.append(asyncio.run(connection.send("1", "loop")))
            results.append(connection.send_soon("1", "thread").result(10))

        with mock.patch.object(sending, "INTERVAL_S", 0.01):
            thread = threading.Thread(target=other_thread)
            thread.start()
            await until(lambda: len(results) == 2, 10)
            thread.join()
        self.assertTrue(all(r.ok for r in results))
        self.assertEqual(self.kick.posted, [("100", "hello"), ("100", "loop"), ("100", "thread")])
        await connection.stop()
        self.assertIsNone(sitepush._event_handler)
        self.assertIs((await connection.send("1", "late")).status, SendStatus.FAILED)
        self.assertEqual([t for t in asyncio.all_tasks() if t.get_name().startswith("kick-")], [])

    async def test_one_town_without_a_login(self):
        """It waits for a person, while the other town works and can stop at any time."""
        await self.save("200")
        connection = self.connection(kick_channel("first", "1", "100"), kick_channel("second", "2", "200"))
        with self.assertLogs("bot.kick", "WARNING") as logs:
            connection.start()
            self.assertTrue((await connection.send("2", "hi")).ok)
            self.assertIs((await connection.send("1", "hi")).status, SendStatus.NO_LOGIN)
            await until(lambda: any("Open http://127.0.0.1:" in x for x in logs.output))
        self.assertEqual(self.kick.posted, [("200", "hi")])
        await asyncio.wait_for(connection.stop(), 5)

    async def test_kick_down_at_the_start(self):
        await self.save(expires_in=-10)
        self.kick.answers = {"refresh_token": [(500, "x")], "client_credentials": [(500, "x")]}
        connection = self.connection()
        with mock.patch.object(connection_module, "RETRY_FIRST", 0.05):
            with self.assertLogs("bot.kick", "WARNING"):
                connection.start()
                await until(lambda: self.kick.subscribed)
                await until(lambda: self.kick.called("refresh_token")[1:])
        self.assertTrue((await connection.send("1", "hi")).ok)
        self.assertEqual(self.api.client_id, "client-id")
        self.assertNotIn(APP_TOKEN, repr(connection.settings))

    async def test_one_towns_subscription_failing_leaves_the_others(self):
        await self.save("100")
        self.kick.answers["list"] = [(403, {"message": "no"})]
        connection = self.connection(kick_channel("first", "1", "100"), kick_channel("second", "2", "200"))
        with self.assertLogs("bot.kick", "WARNING") as logs:
            connection.start()
            await until(lambda: self.kick.subscribed)
        self.assertEqual([x["broadcaster_user_id"] for x in self.kick.subscribed], [200])
        self.assertTrue(any("first" in x and "no" in x for x in logs.output))

    async def test_received_through_the_site_handler(self):
        await self.save()
        connection = self.connection()
        heard = []
        connection.add_listener(heard.append)
        connection.start()
        self.assertTrue(await sitepush._event_handler({
            "source": "kick", "id": "e1", "kind": CHAT, "version": "1", "at": time.time(), "payload": message(),
        }))
        await until(lambda: heard)
        self.assertEqual(heard[0].town, "town")


class FakeSite:
    """The push channel to the site, for `can_chat`."""

    def __init__(self):
        self.gone_for = 0.0

    def connected_within(self, seconds):
        return self.gone_for <= seconds


class CanChat(KickCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.site = FakeSite()
        self.enterContext(mock.patch.object(sitepush, "publisher", lambda: self.site))
        self.enterContext(mock.patch.object(sending, "INTERVAL_S", 0.001))
        self.connection = KickConnection([kick_channel()], kick_settings(), api=self.api)
        self.addAsyncCleanup(self.connection.stop)
        self.addCleanup(sitepush.set_event_handler, None)

    async def start(self):
        await self.save()
        self.connection.start()
        await until(lambda: self.connection.can_chat("1"))

    async def test_only_with_a_login_and_a_subscription(self):
        self.assertFalse(self.connection.can_chat("1"), "before the start")
        self.kick.answers["list"] = [(500, "x")]
        await self.save()
        with mock.patch.object(connection_module, "RETRY_FIRST", 0.2):
            self.connection.start()
            await until(lambda: self.connection._towns["1"].login.works)
            await until(lambda: self.kick.called("list"))
            self.assertFalse(self.connection.can_chat("1"), "Kick hasn't said it sends the chat")
            await until(lambda: self.connection.can_chat("1"))
        self.assertFalse(self.connection.can_chat("2"))
        login = self.connection._towns["1"].login
        with mock.patch.object(login, "_refused", "no"):
            self.assertFalse(self.connection.can_chat("1"))
        await self.connection.stop()
        self.assertFalse(self.connection.can_chat("1"))

    async def test_off(self):
        connection = KickConnection([kick_channel()], kick_settings(kick_enabled=False), api=self.api)
        connection.start()
        self.assertFalse(connection.can_chat("1"))
        self.assertEqual((connection._tasks, sitepush._event_handler), ([], None))

    async def test_a_short_restart_of_the_site_changes_nothing(self):
        await self.start()
        for gone_for, expected in ((5, True), (59, True), (61, False), (0, True)):
            self.site.gone_for = gone_for
            self.assertEqual(self.connection.can_chat("1"), expected, gone_for)
        self.site = None
        self.assertFalse(self.connection.can_chat("1"))

    async def test_a_ban_stops_it_and_a_refused_text_does_not(self):
        await self.start()
        with self.assertLogs("bot.kick", "WARNING"):
            self.kick.answers["chat"] = [(400, {"message": "bad text"})] * 4
            for _ in range(4):
                self.assertFalse((await self.connection.send("1", "x")).ok)
            self.assertTrue(self.connection.can_chat("1"))
            self.kick.answers["chat"] = [(403, {"message": "banned"}), None, (403, {}), (403, {})]
            await self.connection.send("1", "x")
            self.assertTrue(self.connection.can_chat("1"), "one can be about the message")
            self.assertTrue((await self.connection.send("1", "x")).ok)
            await self.connection.send("1", "x")
            self.assertTrue(self.connection.can_chat("1"))
            await self.connection.send("1", "x")
        self.assertFalse(self.connection.can_chat("1"))
        sender = self.connection._towns["1"].sender
        sender._refused_at -= sending.REFUSED_S
        self.assertTrue(self.connection.can_chat("1"), "it tries again")

    async def test_events_that_never_arrive(self):
        """Kick's subscription looks fine, but nothing comes, not even what the bot said."""
        await self.start()
        town = self.connection._towns["1"]
        for _ in range(3):
            self.assertTrue((await self.connection.send("1", "x")).ok)
        self.assertTrue(self.connection.can_chat("1"), "they may be on their way")
        town.unheard_since -= 100
        self.assertFalse(self.connection.can_chat("1"))
        town.unheard_since -= 600
        self.assertTrue(self.connection.can_chat("1"), "it tries again")
        town.unheard_since += 600
        await sitepush._event_handler({
            "source": "kick", "id": "e1", "kind": CHAT, "version": "1", "at": time.time(), "payload": message(),
        })
        self.assertTrue(self.connection.can_chat("1"))
        self.assertEqual(town.unheard, 0)

    async def test_the_changes_are_logged(self):
        with mock.patch.object(connection_module, "WATCH_EVERY", 0.01):
            with self.assertLogs("bot.kick.connection", "INFO") as logs:
                await self.start()
                await until(lambda: any("The bot chats in town on Kick" in x for x in logs.output))
                self.site.gone_for = 100
                await until(lambda: any(x.startswith("WARNING") and "No Kick chat in town: the site" in x for x in logs.output))
                count = len(logs.output)
                await asyncio.sleep(0.05)
                self.assertEqual(len(logs.output), count)


if __name__ == "__main__":
    unittest.main()
