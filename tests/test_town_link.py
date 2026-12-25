"""Run with: python -m unittest tests.test_town_link

Towns whose game is the middleman's client and whose RavenBot is the hosted one
(Kick), next to towns with their own RavenBot.
"""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from bot import gameio, middleman, ravenfallchannel
from bot.config import ChannelConfig, ConfigError
from bot.messageprocessor import MessageMetadata
from bot.models import RFChannelSubEvent
from bot.ravenfallmanager import RFChannelManager
from bot.townlink import NO_ID, Origin, TownLink
from tests.async_case import AsyncTestCase
from tests.shared_loc import shared_localization
from tests.test_channel_bugfixes import make_town, set_env

KICK_LINK = TownLink("rf_town", "hosted", ("kick",), "http://new:7111")
TWITCH_SENDER = {
    "Id": "player-id", "CharacterId": "char-id", "Username": "alice", "DisplayName": "Alice",
    "Platform": "twitch", "PlatformId": "5", "IsModerator": False, "IsBroadcaster": False,
}
KICK_SENDER = {**TWITCH_SENDER, "Platform": "kick", "PlatformId": "77", "Color": "#fff"}


def command(identifier="join", sender=None, cid="c1", content='""'):
    return {"Identifier": identifier, "CorrelationId": cid, "Sender": sender, "Content": content}


def game_message(text, platform="kick", args=(), cid="c1"):
    return {
        "Identifier": "message", "Format": text, "Args": list(args), "CorrelationId": cid, "Category": "", "Tags": [],
        "Recipent": {
            "Platform": platform, "PlatformId": "77", "PlatformUserName": "alice" if platform != "system" else None,
            "CharacterId": "char-id", "UserId": "player-id",
        },
    }


def kick_town():
    town = make_town()
    town._link = KICK_LINK
    town.rfloc = shared_localization()
    town.cooldowns = ravenfallchannel.Cooldown()
    town.autojoin_done_at = {}
    town.named_observes, town.island_info_requests = [], []
    town.auto_end_ravebridge = True
    town.ravenfall_loc_strings_path = None
    town.record_user = mock.AsyncMock()
    town.record_sender_data = mock.AsyncMock()
    town.record_character = mock.AsyncMock()
    town.process_auto_raid_sessionless = mock.AsyncMock()
    town.fetch_training = mock.AsyncMock()
    town.get_player = mock.AsyncMock(return_value={})
    return town


def patch_middleman(test, **replies):
    """Fakes every middleman call; returns them by name."""
    calls = {}
    for name in (
        "send_to_client", "send_to_server", "send_to_server_and_wait_response", "send_to_client_and_wait_response",
        "ensure_connected", "force_reconnect", "get_connection_status",
    ):
        calls[name] = mock.AsyncMock(return_value=replies.get(name, {"success": True}))
        patcher = mock.patch.object(middleman, name, calls[name])
        patcher.start()
        test.addCleanup(patcher.stop)
    return SimpleNamespace(**calls)


class Config(unittest.TestCase):
    def town(self, **extra):
        return ChannelConfig.from_dict({"channel_id": "1", "channel_name": "town", "rf_query_url": "http://a", **extra})

    def test_defaults_are_twitch_with_our_own_ravenbot(self):
        config = self.town(middleman_connection_id="x")
        self.assertEqual((config.platforms, config.ravenbot, config.middleman_url), (("twitch",), "local", ""))
        self.assertTrue(config.on_twitch)
        self.assertEqual(TownLink.from_config(config), TownLink("x"))

    def test_kick_town(self):
        config = self.town(platforms=["Kick"], ravenbot="hosted", middleman_url="http://new:7111/")
        link = TownLink.from_config(config)
        self.assertFalse(link.on_twitch)
        self.assertTrue(link.hosted)
        self.assertEqual(link.middleman_url, "http://new:7111")

    def test_the_settings_are_independent(self):
        self.assertTrue(self.town(ravenbot="hosted").on_twitch)
        self.assertEqual(self.town(platforms="kick").ravenbot, "local")
        self.assertEqual(self.town(platforms=["twitch", "kick"]).platforms, ("twitch", "kick"))

    def test_mistakes_are_refused(self):
        for extra in ({"platforms": []}, {"platforms": ["youtube"]}, {"ravenbot": "remote"}, {"ravenbot": None}):
            with self.assertRaises(ConfigError, msg=extra):
                self.town(**extra)


class Link(AsyncTestCase):
    def test_origins(self):
        for source, local, hosted in (
            ("CLIENT", Origin.RAVENBOT, Origin.GAME),
            ("SERVER", Origin.GAME, Origin.RAVENBOT),
            ("API-CLIENT", Origin.API_TO_GAME, Origin.API_TO_RAVENBOT),
            ("API-SERVER", Origin.API_TO_RAVENBOT, Origin.API_TO_GAME),
            ("other", None, None),
        ):
            self.assertIs(TownLink("x").origin(source), local, source)
            self.assertIs(KICK_LINK.origin(source), hosted, source)

    async def test_local_town_sends_as_before(self):
        calls = patch_middleman(self)
        link = TownLink("rf_town")
        message = json.dumps(command(sender=TWITCH_SENDER))
        await link.send_to_game(message)
        calls.send_to_server.assert_awaited_once_with("rf_town", message)
        await link.send_to_game_and_wait(message, timeout=5)
        calls.send_to_server_and_wait_response.assert_awaited_once_with("rf_town", message, timeout=5)
        await link.send_to_ravenbot("{}")
        calls.send_to_client.assert_awaited_once_with("rf_town", "{}")
        await link.reconnect(60)
        calls.force_reconnect.assert_awaited_once_with("rf_town", 60)

    async def test_hosted_town_sends_the_other_way_round(self):
        calls = patch_middleman(self)
        message = json.dumps(command(sender=KICK_SENDER))
        await KICK_LINK.send_to_game(message)
        calls.send_to_client.assert_awaited_once_with(
            "rf_town", message, drop_replies=True, api_url="http://new:7111")
        await KICK_LINK.send_to_game_and_wait(message, timeout=5)
        calls.send_to_client_and_wait_response.assert_awaited_once_with(
            "rf_town", message, timeout=5, api_url="http://new:7111")
        calls.send_to_server.assert_not_awaited()
        await KICK_LINK.send_to_ravenbot("{}")
        calls.send_to_server.assert_awaited_once_with("rf_town", "{}", api_url="http://new:7111")

    async def test_hosted_town_is_never_reconnected(self):
        calls = patch_middleman(self)
        await KICK_LINK.ensure_connected(60)
        await KICK_LINK.reconnect(60)
        calls.ensure_connected.assert_not_awaited()
        calls.force_reconnect.assert_not_awaited()

    def test_twitch_senders_lose_their_ids_on_kick(self):
        sent = json.loads(KICK_LINK.for_game(json.dumps(command(sender=TWITCH_SENDER))))["Sender"]
        self.assertEqual((sent["Username"], sent["Platform"], sent["PlatformId"]), ("alice", None, None))
        self.assertEqual((sent["Id"], sent["CharacterId"]), (NO_ID, NO_ID))

    async def test_only_a_join_keeps_a_twitch_id_on_kick(self):
        calls = patch_middleman(self)
        await KICK_LINK.send_join(json.dumps(command("join", TWITCH_SENDER, cid=None)))
        (connection, message), options = calls.send_to_client.await_args
        message = json.loads(message)
        self.assertEqual((connection, options), ("rf_town", {"drop_replies": True, "api_url": "http://new:7111"}))
        self.assertEqual(message["Sender"], TWITCH_SENDER)
        self.assertTrue(message["CorrelationId"])

        # An ordinary send of the same join still loses it
        await KICK_LINK.send_to_game(json.dumps(command("join", TWITCH_SENDER)))
        self.assertIsNone(json.loads(calls.send_to_client.await_args.args[1])["Sender"]["PlatformId"])

        calls.send_to_client.reset_mock()
        for message in (
            command("leave", TWITCH_SENDER), command("join", {**TWITCH_SENDER, "PlatformId": None}),
            command("join", {**TWITCH_SENDER, "Platform": None}),
        ):
            with self.assertRaises(ValueError):
                await KICK_LINK.send_join(json.dumps(message))
        calls.send_to_client.assert_not_awaited()

    async def test_join_on_a_local_town(self):
        calls = patch_middleman(self)
        message = json.dumps(command("join", TWITCH_SENDER))
        await TownLink("rf_town").send_join(message)
        calls.send_to_server.assert_awaited_once_with("rf_town", message)

    def test_a_missing_correlation_id_is_filled_in(self):
        ids = {json.loads(KICK_LINK.for_game(json.dumps(command(cid=None))))["CorrelationId"] for _ in range(2)}
        self.assertEqual(len(ids), 2)
        self.assertNotIn(None, ids)

    def test_game_connected(self):
        status = middleman.ConnectionStatus("x", client_connected=True, server_connected=False)
        self.assertTrue(KICK_LINK.game_connected(status))
        self.assertFalse(TownLink("x").game_connected(status))


class ApiAddress(AsyncTestCase):
    async def test_a_town_can_have_its_own_middleman(self):
        set_env(self, RF_MIDDLEMAN_HOST="main", RF_MIDDLEMAN_PORT="7101")
        response = mock.MagicMock(status=200)
        response.json = mock.AsyncMock(return_value={"success": True})
        session = mock.MagicMock()
        session.post.return_value.__aenter__ = mock.AsyncMock(return_value=response)
        with mock.patch.object(middleman, "get_session", return_value=session):
            await middleman.send_to_client("c", "{}", drop_replies=True, api_url="http://new:7111")
            await middleman.send_to_client("c", "{}")
        own, main = session.post.call_args_list
        self.assertEqual(own.args[0], "http://new:7111/api/send-to-client")
        self.assertIs(own.kwargs["json"]["dropReplies"], True)
        self.assertNotIn("dropReplies", main.kwargs["json"])
        self.assertTrue(main.args[0].endswith("7101/api/send-to-client"), main.args[0])


class Routing(AsyncTestCase):
    async def handle(self, source, message, link=KICK_LINK):
        town = SimpleNamespace(
            middleman_connection_id="rf_town", link=link,
            event_ravenbot_message=mock.AsyncMock(), event_ravenfall_message=mock.AsyncMock(),
            process_ravenbot_message=mock.AsyncMock(return_value={"from": "ravenbot"}),
            process_ravenfall_message=mock.AsyncMock(return_value={"from": "game"}),
            expect_ravenbot_chat=mock.Mock(),
        )
        manager = RFChannelManager.__new__(RFChannelManager)
        manager.channels = [town]
        metadata = MessageMetadata(source=source, connection_id="rf_town", is_api=source.startswith("API"))
        return town, await manager.handle_processor_message(message, metadata, mock.Mock())

    async def test_the_client_is_the_game(self):
        self.assertEqual((await self.handle("CLIENT", {}))[1], {"message": {"from": "game"}})
        self.assertEqual((await self.handle("SERVER", {}))[1], {"message": {"from": "ravenbot"}})
        self.assertEqual((await self.handle("CLIENT", {}, TownLink("rf_town")))[1], {"message": {"from": "ravenbot"}})

    async def test_connection_messages_are_left_alone(self):
        for identifier in ("session", "ping", "pong"):
            for source in ("CLIENT", "SERVER"):
                message = {"Identifier": identifier, "Content": "{}"}
                town, reply = await self.handle(source, message)
                self.assertEqual(reply, {"message": message})
                town.process_ravenbot_message.assert_not_awaited()
                town.process_ravenfall_message.assert_not_awaited()


class KickTown(AsyncTestCase):
    async def test_commands_reach_the_game_and_no_twitch_record_is_made(self):
        town = kick_town()
        for identifier, content in (
            ("join", '""'), ("inspect", '""'), ("get_loot", '""'), ("task", '""'), ("leave", '""'),
            ("tower_command", '"close"'), ("tower_command", '"rush stop"'), ("set_player_scale", "3.0"),
        ):
            message = command(identifier, dict(KICK_SENDER), content=content)
            self.assertEqual(await town.process_ravenbot_message(dict(message), None), message, identifier)
        await asyncio.sleep(0)
        town.record_user.assert_not_called()
        town.record_sender_data.assert_not_called()

    async def test_messages_without_a_sender_pass(self):
        message = {"Identifier": "something", "Content": "{}"}
        self.assertEqual(await kick_town().process_ravenbot_message(dict(message), None), message)

    async def test_an_observed_player_keeps_their_kick_identity(self):
        town = kick_town()
        await town.process_ravenbot_message(command(sender=dict(KICK_SENDER)), None)
        named = {**KICK_SENDER, "PlatformId": None, "Username": "Alice"}
        seen = await town.process_ravenbot_message(command("observe", named), None)
        self.assertEqual(seen["Sender"]["PlatformId"], "77")
        unknown = {**named, "Username": "heim"}
        self.assertEqual((await town.process_ravenbot_message(command("observe", unknown), None))["Sender"], unknown)

    async def test_announcements_are_not_swallowed(self):
        town = kick_town()
        for text in ("{multiplier}x multiplier", "Anything at all", "Anything at all", "Anything at all"):
            out = await town.process_ravenfall_message(game_message(text, "system"), None)
            self.assertNotIn("block", out, text)

    async def test_system_keys_the_bot_replaces_on_twitch_go_through(self):
        for key in ("dungeon_spawned", "raid_start", "multiplier_ended"):
            for on_twitch in (False, True):
                town = kick_town()
                if on_twitch:
                    town._link = TownLink("rf_town")
                town._record_loot = town._track_autojoin = town.note_loot_event_message = mock.Mock()
                match = SimpleNamespace(key=key, extract_args=lambda *_: {})
                with mock.patch.object(town.rfloc, "identify_string", return_value=match):
                    out = await town.process_ravenfall_message(game_message("text", "system"), None)
                self.assertEqual(out.get("block", False), on_twitch, key)

    async def test_replies_are_translated_but_kick_users_not_recorded(self):
        town = kick_town()
        town.ravenfall_loc_strings_path = "x"
        with mock.patch.object(town.rfloc, "translate_string", return_value="translated"):
            out = await town.process_ravenfall_message(game_message("Hello {name}", args=["a"]), None)
        self.assertEqual((out["Format"], out["Args"]), ("translated", []))
        await asyncio.sleep(0)
        town.record_character.assert_not_called()
        town.process_auto_raid_sessionless.assert_not_called()

    async def test_long_replies_are_split_for_kick(self):
        calls = patch_middleman(self)
        town = kick_town()
        town.ravenfall_loc_strings_path = "x"
        with mock.patch.object(town.rfloc, "translate_string", return_value="word " * 190):
            out = await town.process_ravenfall_message(game_message("long"), None)
        self.assertEqual(out, {"block": True})
        await asyncio.sleep(0.3)
        parts = [json.loads(c.args[1])["Format"] for c in calls.send_to_server.await_args_list]
        self.assertEqual(" ".join(parts).split(), ["word"] * 190)
        self.assertTrue(all(len(f"@alice, {p}") <= 499 for p in parts))

    async def test_streamer_commands_go_straight_to_the_game(self):
        town = kick_town()
        calls = patch_middleman(self)
        town.get_sender_data = mock.AsyncMock(return_value=dict(TWITCH_SENDER))
        await town.run_streamer_command("tower rush stop", "tower_command", "rush stop")
        await town.run_streamer_command("dungeon stop", "dungeon_stop")
        await town.set_town_boost("Mining")
        await asyncio.sleep(0.05)
        sent = [json.loads(c.args[1]) for c in calls.send_to_client_and_wait_response.await_args_list]
        self.assertEqual(
            [(m["Identifier"], json.loads(m["Content"])) for m in sent],
            [("tower_command", "rush stop"), ("dungeon_stop", {}), ("set_village_huts", "mining")],
        )
        self.assertTrue(all(m["Sender"]["IsBroadcaster"] and m["Sender"]["Platform"] is None for m in sent))
        self.assertEqual(len({m["CorrelationId"] for m in sent}), 3)

    async def test_streamer_commands_are_said_in_twitch_chat(self):
        town = make_town()
        await town.run_streamer_command("dungeon stop", "dungeon_stop")
        town.send_chat_message.assert_awaited_once_with("!dungeon stop")

    async def test_chat_goes_nowhere(self):
        town = kick_town()
        del town.send_chat_message
        town.manager.chat = mock.Mock()
        await town.send_chat_message("hello")
        await town.send_announcement("hello")
        self.assertEqual(town.manager.chat.mock_calls, [])

    async def test_replies_to_the_bot_are_not_forwarded(self):
        reply = {"success": True, "timeout": False, "responses": [game_message("Hi")]}
        calls = patch_middleman(self, send_to_client_and_wait_response=reply)
        result = await gameio.send_ravenfall(kick_town(), json.dumps(command(sender=TWITCH_SENDER)))
        self.assertEqual(result.formatted_response, "Hi")
        calls.send_to_server.assert_not_awaited()

    async def test_the_bot_says_the_answers_ravenbot_is_not_given(self):
        answers = []
        patch_middleman(self, send_to_client_and_wait_response={"success": True, "timeout": False, "responses": answers})
        town = kick_town()
        message = json.dumps(command(sender=TWITCH_SENDER))
        with mock.patch.object(type(town), "has_chat", True):
            for answer, forward, said in (
                (game_message("You gifted {giftCount}x {itemName} to {player}!", None, (5, "Rune", "bob")), True, "@alice You gifted 5x Rune to bob!"),
                (game_message("Hi"), False, None),
                (game_message(" "), True, None),
            ):
                answers[:] = [answer]
                town.send_chat_message = mock.AsyncMock()
                await gameio.send_ravenfall(town, message, forward=forward)
                self.assertEqual([c.args[0] for c in town.send_chat_message.await_args_list], [said] if said else [])
            # What was sent has happened, whatever chat does
            town.send_chat_message = mock.AsyncMock(side_effect=RuntimeError("no chat"))
            answers[:] = [game_message("Hi")]
            with self.assertLogs(ravenfallchannel.logger, "WARNING"):
                self.assertEqual((await gameio.send_ravenfall(town, message)).formatted_response, "Hi")


class NoLocalRavenBot(AsyncTestCase):
    def setUp(self):
        self.processes = {}
        for name in ("start_process", "stop_process", "restart_process", "list_box_processes"):
            self.processes[name] = mock.AsyncMock(return_value=set())
            patcher = mock.patch.object(ravenfallchannel, name, self.processes[name])
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_ravenbot_is_never_touched(self):
        town = kick_town()
        del town.restart_ravenbot
        await town.start_ravenbot_if_down()
        self.assertEqual(await town.start_ravenbot(), (0, ""))
        await town.stop_ravenbot()
        await town.restart_ravenbot()
        for name, process in self.processes.items():
            process.assert_not_awaited()

    async def test_watchdog_is_off(self):
        town = kick_town()
        town._await_ravenbot_response = mock.AsyncMock()
        await town._monitor_ravenbot_response_task("stats")
        town._await_ravenbot_response.assert_not_awaited()

    async def test_game_restart_finishes_without_a_ravenbot(self):
        set_env(self, RAVENFALL_FOLDER="game")
        calls = patch_middleman(self)
        self.processes["start_process"].return_value = (0, "")
        self.processes["list_box_processes"].return_value = set()
        town = kick_town()
        town.restart_timeout = 5
        town.ravenfall_start_script = "start.bat"
        town.get_query = mock.AsyncMock(return_value={"authenticated": True})
        real_sleep = asyncio.sleep
        with mock.patch.object(ravenfallchannel.asyncio, "sleep", lambda _s: real_sleep(0)):
            self.assertTrue(await town._launch_ravenfall(False, None, False))
        self.processes["start_process"].assert_awaited_once()
        calls.force_reconnect.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
