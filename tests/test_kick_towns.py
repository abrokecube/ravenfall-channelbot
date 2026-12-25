"""Towns whose Kick chat the bot is in: what it says there, and what it answers in place of the
official RavenBot (bot/ravenfallchannel.py)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from bot import lootlog, ravenfallchannel
from bot.chatmessage import TownMessage
from bot.config import KICK, TWITCH
from bot.kick.connection import KickConnection
from bot.kick.sending import SendResult, SendStatus
from bot.ravenfallchannel import RFChannel
from bot.ravenfallmanager import RFChannelManager
from bot.townlink import TownLink
from database.models import Character
from tests.async_case import AsyncTestCase
from tests.fake_chat import ready_chat
from tests.fake_kick import kick_settings, until
from tests.test_channel_bugfixes import make_town, set_env
from tests.test_identity import CHAR, OTHER_CHAR, TWITCH_ID
from tests.test_identity_towns import TownCase
from tests.test_kick_events import incoming
from tests.test_town_link import KICK_LINK, KICK_SENDER, command, game_message, kick_town, patch_middleman

BOTH = TownLink("rf_town", "hosted", (TWITCH, KICK), "http://new:7111")
GAME_REPLY = {
    "Identifier": "message", "Format": "https://www.ravenfall.stream/inspect/x", "CorrelationId": "m1",
    "Recipent": {"Platform": None, "PlatformUserName": "bob"},
}
SENT = SendResult(SendStatus.SENT, ("k1",))
REFUSED = SendResult(SendStatus.FAILED, error="banned")


class FakeKickConnection(KickConnection):
    """A connection whose chat works or doesn't, as the test says."""

    def __init__(self):
        super().__init__([], kick_settings())
        self.works = True
        self.said: list[tuple[str, str | None]] = []
        self.result: SendResult | None = SENT  # None: Kick takes its time
        self.seen: set[str] = set()

    def can_chat(self, channel_id):
        return self.works

    def has_seen(self, message_id):
        return message_id in self.seen

    def send_soon(self, channel_id, text, *, reply_to=None):
        self.said.append((text, reply_to))
        future = concurrent.futures.Future()
        if self.result is not None:
            future.set_result(self.result)
        return future


def chatty(town: RFChannel, link: TownLink = KICK_LINK, twitch: bool = False) -> RFChannel:
    """`town` with the bot in its Kick chat, and in its Twitch chat if it says so."""
    town._link = link
    town.manager.kick = FakeKickConnection()
    town.manager.chat = ready_chat() if twitch else None
    town.__dict__.pop("send_chat_message", None)
    return town


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


def to_ravenbot(calls) -> list[dict]:
    return [json.loads(c.args[1]) for c in calls.send_to_server.await_args_list]


class Saying(AsyncTestCase):
    def setUp(self):
        set_env(self, BOT_USER_ID="99")
        self.calls = patch_middleman(self)
        self.town = chatty(kick_town())
        self.kick = self.town.manager.kick

    def test_has_chat(self):
        town = self.town
        self.assertTrue(town.has_chat and town.can_chat_on(KICK))
        self.kick.works = False
        self.assertFalse(town.has_chat)
        self.kick.works = True
        # A Twitch town never has Kick chat, and Twitch's refusals say nothing about Kick
        self.assertFalse(chatty(make_town(), TownLink("x")).has_chat)
        town.manager.chat_refusals = SimpleNamespace(refuses=lambda _name: True)
        self.assertTrue(town.has_chat)
        both = chatty(kick_town(), BOTH, twitch=True)
        both.manager.chat_refusals = town.manager.chat_refusals
        self.assertEqual((both.can_chat_on(TWITCH), both.can_chat_on(KICK), both.has_chat), (False, True, True))
        del town.manager.kick
        self.assertFalse(town.has_chat)

    async def test_nobody_waits_for_kick(self):
        self.kick.result = None  # never posted
        await asyncio.wait_for(self.town.send_chat_message("hello\nthere", reply_id="m1"), 1)
        await asyncio.wait_for(self.town.send_announcement("news"), 1)
        self.assertEqual(self.kick.said, [("hello - there", "m1"), ("news", None)])

    async def test_ravenbot_says_what_kick_did_not_take(self):
        for result, handed in (
            (SENT, False), (REFUSED, True), (SendResult(SendStatus.NO_LOGIN), True), (SendResult(SendStatus.DROPPED), True),
            # It may be there, or part of it is: never twice
            (SendResult(SendStatus.UNKNOWN), False), (SendResult(SendStatus.FAILED, ("k1",)), False),
        ):
            with self.subTest(result):
                self.calls.send_to_server.reset_mock()
                self.kick.result = result
                await self.town.send_chat_message("hello", reply_id="m1")
                await settle()
                said = to_ravenbot(self.calls)
                self.assertEqual(len(said), handed)
                if handed:
                    self.assertEqual((said[0]["Format"], said[0]["CorrelationId"]), ("hello", "m1"))
                    self.assertEqual((said[0]["Recipent"]["Platform"], said[0]["Recipent"]["PlatformUserName"]), (KICK, ""))

    async def test_chat_that_goes_away_after_something_was_kept_back(self):
        town = self.town
        self.kick.works = False
        await town.send_chat_message("nobody waits for this")
        await settle()
        self.calls.send_to_server.assert_not_awaited()
        self.kick.works = True
        self.assertTrue(town.answers_for_ravenbot("system"))
        self.kick.works = False
        await town.send_chat_message("the drops")
        await settle()
        self.assertEqual([m["Format"] for m in to_ravenbot(self.calls)], ["the drops"])
        town.kick_owed_until = float("-inf")
        await town.send_chat_message("later")
        await settle()
        self.assertEqual((len(to_ravenbot(self.calls)), self.kick.said), (1, []))

    async def test_no_commands_in_kick_chat(self):
        """The hosted RavenBot would run the bot's own."""
        for text in ("!town mining", "?sailall"):
            await self.town.send_chat_message(text)
        self.assertEqual(self.kick.said, [])
        self.calls.send_to_server.assert_not_awaited()

    async def test_streamer_commands(self):
        await self.town.set_town_boost("Mining")
        await settle()
        sent = json.loads(self.calls.send_to_client_and_wait_response.await_args.args[1])
        self.assertEqual((sent["Identifier"], sent["Sender"]["IsBroadcaster"]), ("set_village_huts", True))
        self.assertEqual(self.kick.said, [("Sent !town mining to the game.", None)])
        for answer, said in (
            ({"success": False, "error": "x"}, []),
            ({"success": True, "timeout": True}, ["Sent !town mining to the game."]),
            ({"success": True, "timeout": False, "responses": [game_message("Done")]}, ["@alice Done"]),
        ):
            self.kick.said.clear()
            self.calls.send_to_client_and_wait_response.return_value = answer
            await self.town.set_town_boost("Mining")
            await settle()
            self.assertEqual(self.kick.said, [(text, None) for text in said])

        both = chatty(kick_town(), BOTH, twitch=True)
        await both.set_town_boost("Mining")
        both.manager.chat.send_message.assert_awaited_once_with("town", "!town mining", reply_id=None)
        self.assertEqual(both.manager.kick.said, [])

    async def test_a_blocked_answer_is_not_said(self):
        self.calls.send_to_client_and_wait_response.return_value = {
            "success": True, "timeout": False, "responses": [game_message("secret"), game_message("Moved to {place}", args=["Kyo"])],
        }
        process = self.town.process_ravenfall_message

        async def blocks_one(message, metadata):
            return {"block": True} if message["Format"] == "secret" else await process(message, metadata)

        self.town.process_ravenfall_message = blocks_one
        await self.town.command_game(json.dumps(command("observe")))
        await settle()
        self.assertEqual(self.kick.said, [("@alice Moved to Kyo", None)])

    async def test_a_town_on_both(self):
        town = chatty(kick_town(), BOTH, twitch=True)
        kick, twitch = town.manager.kick, town.manager.chat
        await town.send_chat_message("to all")
        twitch.send_message.assert_awaited_once_with("town", "to all", reply_id=None)
        self.assertEqual(kick.said, [("to all", None)])
        twitch.send_message.reset_mock()
        kick.said.clear()

        kick.seen.add("kick-1")
        town.kick_message_ids.append("kick-2")  # only RavenBot has told of it
        for reply_id in ("kick-1", "kick-2", "twitch-1"):
            await town.send_chat_message("reply", reply_id=reply_id)
        self.assertEqual(kick.said, [("reply", "kick-1"), ("reply", "kick-2")])
        twitch.send_message.assert_awaited_once_with("town", "reply", reply_id="twitch-1")

        kick.said.clear()
        await town.send_announcement("news", "blue")
        twitch.twitch.send_chat_announcement.assert_awaited_once_with("1", "99", "news", "blue")
        self.assertEqual(kick.said, [("news", None)])

        # Twitch failing is the caller's to know, as before. Kick still has it
        twitch.send_message.side_effect = RuntimeError("x")
        with self.assertRaises(RuntimeError):
            await town.send_chat_message("oops")
        self.assertEqual(kick.said[-1], ("oops", None))

    def test_who_answers_for_ravenbot(self):
        town = chatty(kick_town(), BOTH, twitch=True)
        for twitch, kick, expected in (
            (True, True, (True, True, True)), (True, False, (False, True, False)), (False, True, (False, False, True)),
        ):
            town.manager.chat = ready_chat() if twitch else None
            town.manager.kick.works = kick
            self.assertEqual(tuple(town.answers_for_ravenbot(x) for x in ("system", TWITCH, KICK)), expected)
        # Our own RavenBot isn't on Kick, so only Twitch matters for what it says
        local = chatty(kick_town(), TownLink("x", "local", (TWITCH, KICK)), twitch=True)
        local.manager.kick.works = False
        self.assertTrue(local.answers_for_ravenbot("system"))
        self.assertTrue(make_town().answers_for_ravenbot("system") and make_town().answers_for_ravenbot(None))


class FromTheGame(AsyncTestCase):
    def setUp(self):
        self.calls = patch_middleman(self)
        self.town = chatty(kick_town())
        self.kick = self.town.manager.kick

    async def process(self, key, message, args=None):
        match = SimpleNamespace(key=key, extract_args=lambda *_: args or {})
        with mock.patch.object(self.town.rfloc, "identify_string", return_value=match):
            return await self.town.process_ravenfall_message(message, None)

    async def test_announcements_the_bot_makes_itself(self):
        for key in ("dungeon_spawned", "raid_start", "multiplier_ended"):
            for works in (True, False, True):
                self.town._record_loot = self.town._track_autojoin = self.town.note_loot_event_message = mock.Mock()
                self.kick.works = works
                out = await self.process(key, game_message("text", "system"))
                self.assertEqual(out.get("block", False), works, key)

    async def test_the_same_announcement_many_times(self):
        blocked = []
        self.kick.result = REFUSED
        with mock.patch.object(self.town.rfloc, "translate_string", return_value="Anything at all"):
            for _ in range(6):
                out = await self.process("some_key", game_message("Anything at all", "system"))
                blocked.append(out.get("block", False))
        self.assertEqual(blocked, [False, False, True, True, True, True])
        await until(lambda: self.kick.said)
        await settle()
        self.assertIn("Anything at all", to_ravenbot(self.calls)[0]["Format"], "Kick refused it, so RavenBot says it")

    async def test_loot_lists(self):
        out = await self.process("loot", game_message("1x A. 2x B"))
        self.assertEqual((out, self.kick.said), ({"block": True}, [("1x A, 2x B", "c1")]))
        self.kick.works = False
        self.assertNotIn("block", await self.process("loot", game_message("1x A. 2x B")))

    async def test_where_in_the_tower(self):
        self.town.get_players = mock.AsyncMock(return_value=[{"id": "CHAR-ID", "name": "InGame"}])
        await self.town.process_ravenbot_message(command("island_info", dict(KICK_SENDER)), None)
        with mock.patch.object(ravenfallchannel, "GameCharacter") as character:
            character.return_value.place_text.return_value = "on floor 3"
            self.assertEqual(await self.process("busy_in_tower", game_message("no")), {"block": True})
            await until(lambda: self.kick.said)
        self.assertEqual(character.call_args.args[0]["name"], "InGame", "by the character, not the Kick name")
        self.assertEqual(self.kick.said, [("You are on floor 3. Use !tower leave to come back.", "c1")])

    async def test_the_loot_log_has_the_name_in_the_game(self):
        self.town.loot = mock.Mock()
        self.town.cached_players = lambda: [{"id": "char-id", "name": "InGame"}]
        match = SimpleNamespace(extract_args=lambda *_: {"item": "x"})
        key = next(iter(lootlog.ONE_PLAYER_KEYS))
        self.town._record_loot(game_message("text"), match, key)
        self.assertEqual(self.town.loot.on_message.call_args.kwargs, {"recipient": "InGame", "user_id": None})
        self.town.cached_players = lambda: None
        self.town._record_loot(game_message("text"), match, key)
        self.assertEqual(self.town.loot.on_message.call_args.kwargs["recipient"], "alice")


class FromRavenBot(TownCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        set_env(self, KICK_BOT_USER_ID="4", BOT_USER_ID="99")
        self.calls = patch_middleman(self, send_to_client_and_wait_response={"success": True, "responses": [GAME_REPLY]})
        chatty(self.town)
        self.kick = self.town.manager.kick
        self.town.get_players = mock.AsyncMock(return_value=[])
        self.enterContext(mock.patch.multiple(
            ravenfallchannel, INSPECT_FIRST_WAIT=0.05, INSPECT_GRACE=0.01, CHAT_COMMAND_WAIT=0.05, SCALE_CHAT_WAIT=0.05))
        self.enterContext(mock.patch("bot.chatplayer.get_async_session", self.session))

    async def ravenbot(self, identifier, sender=None, **values):
        out = await self.town.process_ravenbot_message(
            command(identifier, dict(sender or KICK_SENDER), cid="m1", **values), None)
        await self.settle()
        return out

    def asked(self) -> list[dict]:
        return [json.loads(c.args[1]) for c in self.calls.send_to_client_and_wait_response.await_args_list]

    async def test_without_chat_the_game_gets_everything(self):
        self.kick.works = False
        for identifier in ("inspect", "get_loot", "tower_command"):
            self.assertIsNotNone(await self.ravenbot(identifier, content='"close"'), identifier)
        self.assertEqual(self.asked(), [])

    async def test_inspect_of_oneself(self):
        """By whose the character is. A player with the chatter's Kick name is somebody else."""
        self.town.get_players.return_value = [
            {"id": OTHER_CHAR, "name": "alice"}, {"id": CHAR, "name": "InGame"},
        ]
        await self.add(Character(id=CHAR, twitch_id=-77), Character(id=OTHER_CHAR, twitch_id=5))
        self.assertIsNone(await self.ravenbot("inspect"))
        asked, = self.asked()
        self.assertEqual((asked["Identifier"], asked["CorrelationId"]), ("inspect", "m1"))
        self.assertEqual((asked["Sender"]["CharacterId"], asked["Sender"]["PlatformId"]), (CHAR, "77"))
        reply, = to_ravenbot(self.calls)
        self.assertEqual((reply["Format"], reply["Recipent"]["Platform"]), (GAME_REPLY["Format"], KICK))

    async def test_inspect_when_only_a_stranger_has_the_name(self):
        self.town.get_players.return_value = [{"id": OTHER_CHAR, "name": "alice"}]
        await self.add(Character(id=OTHER_CHAR, twitch_id=5))
        self.assertIsNone(await self.ravenbot("inspect", {**KICK_SENDER, "Id": ravenfallchannel.NO_ACCOUNT}))
        self.assertEqual(self.asked(), [])
        self.assertEqual(self.kick.said, [("You are not currently playing. Use !join to start playing!", "m1")])

    async def test_inspect_of_another(self):
        self.assertIsNone(await self.ravenbot("inspect", {**KICK_SENDER, "PlatformId": None, "Username": "bob"}))
        asked, = self.asked()
        self.assertEqual((asked["Sender"]["Username"], asked["Sender"]["PlatformId"]), ("bob", None))
        reply, = to_ravenbot(self.calls)
        self.assertEqual((reply["Recipent"]["Platform"], reply["CorrelationId"]), (KICK, "m1"))

    async def test_the_chat_message_of_an_inspect_does_nothing(self):
        await self.town.event_chat_message(TownMessage.from_kick(incoming("!inspect")))
        await self.settle()
        self.assertEqual((self.asked(), self.kick.said), ([], []))

    async def test_commands_the_bot_answers_from_chat(self):
        for identifier, content in (("get_loot", '""'), ("tower_command", '"close"'), ("tower_command", '"rush stop"')):
            self.kick.seen = {"m1"}
            self.assertIsNone(await self.ravenbot(identifier, content=content))
            self.assertEqual(self.asked(), [], identifier)
            # Its chat message never came: the game answers after all, through RavenBot
            self.kick.seen = set()
            with self.assertLogs("bot.ravenfallchannel", "WARNING"):
                self.assertIsNone(await self.ravenbot(identifier, content=content))
            self.assertEqual([m["Identifier"] for m in self.asked()], [identifier])
            self.assertEqual(to_ravenbot(self.calls)[0]["Recipent"]["Platform"], KICK)
            self.calls.send_to_client_and_wait_response.reset_mock()
            self.calls.send_to_server.reset_mock()
        self.assertIsNotNone(await self.ravenbot("tower_command", content='"join"'))

    async def test_big_with_a_name(self):
        self.town.scale_commands = {}
        await self.ravenbot("task", {**KICK_SENDER, "PlatformId": "78", "Username": "bob"})
        await self.town.event_chat_message(TownMessage.from_kick(incoming("!big @Bob")))
        out = await self.ravenbot("set_player_scale", content="3.0")
        self.assertEqual((out["Sender"]["Username"], out["Sender"]["PlatformId"]), ("bob", "78"))

    async def test_tower_answers_get_back_to_chat(self):
        await self.town.force_tower_command("close", correlation_id="m1")
        await self.settle()
        self.assertTrue(self.asked()[0]["Sender"]["IsBroadcaster"])
        self.assertEqual(to_ravenbot(self.calls)[0]["CorrelationId"], "m1")
        self.calls.send_to_client.assert_not_awaited()


class ChatMessages(AsyncTestCase):
    async def test_the_manager_passes_it_to_the_town(self):
        manager = RFChannelManager.__new__(RFChannelManager)
        town = SimpleNamespace(event_kick_message=mock.AsyncMock())
        manager.channel_id_to_channel = {"1": town}
        for started, channel_id, expected in ((False, "1", 0), (True, "2", 0), (True, "1", 1)):
            manager.started = started
            await manager.event_kick_message(incoming(channel_id=channel_id))
            self.assertEqual(town.event_kick_message.await_count, expected)

    async def test_the_bots_and_ravenbots_messages(self):
        town = chatty(kick_town())
        town.event_chat_message = mock.AsyncMock()
        await town.event_kick_message(incoming("!show x", is_own=True))
        await town.event_kick_message(incoming("!show x", is_ravenbot=True))
        town.event_chat_message.assert_not_awaited()
        await town.event_kick_message(incoming("!show x"))
        town.event_chat_message.assert_awaited_once()

    async def test_show_a_player(self):
        calls = patch_middleman(self)
        town = chatty(kick_town())
        town.monitoring_paused = True
        town.get_sender_data = mock.AsyncMock(side_effect=lambda name: {"Username": name})
        for flag, count in ((None, 1), ("is_broadcaster", 0), ("is_moderator", 0)):
            calls.send_to_client_and_wait_response.reset_mock()
            await town.event_kick_message(incoming("!show @Bob", **({flag: True} if flag else {})))
            await settle()
            self.assertEqual(calls.send_to_client_and_wait_response.await_count, count, flag)

    async def test_the_game_is_loading(self):
        town = chatty(kick_town())
        del town.monitor_ravenfall_command
        town.sub_event = ravenfallchannel.RFChannelSubEvent.DUNGEON_PREPARE
        town.dungeon = {"enemies": 12}
        for link, count in ((KICK_LINK, 1), (TownLink("x", "local", (TWITCH, KICK)), 1)):
            town._link = link
            with mock.patch("asyncio.sleep", mock.AsyncMock()):
                await town.event_kick_message(incoming("!join"))
            self.assertEqual(len(town.manager.kick.said), count, "our own RavenBot doesn't read Kick")
        self.assertEqual(town.manager.kick.said[0][1], "m1")
        self.assertIn("(12/49)", town.manager.kick.said[0][0])

    async def test_the_watchdog_leaves_the_hosted_bot_alone(self):
        town = chatty(kick_town())
        del town.monitor_ravenfall_command
        with mock.patch.dict(ravenfallchannel.COMMAND_TIMEOUTS, {"join": 0.01}):
            await town.event_kick_message(incoming("!join"))
            await settle()
        town.ravenbot_waiter.wait_for_message.assert_not_awaited()
        self.assertEqual(town.ravenbot_restart_attempts["count"], 0)


if __name__ == "__main__":
    unittest.main()
