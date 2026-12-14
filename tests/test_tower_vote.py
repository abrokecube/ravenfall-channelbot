"""`!towerrushstop` and `!towerrestart`: the chat votes that take over the game's
`!tower rush stop` and `!tower close` (bot/towervote.py, bot/cogs/tower_vote.py)."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from bot import eventinfo, towervote
from bot.cogs import tower_vote
from bot.cogs.tower_vote import TowerVoteCog
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import Dispatcher, EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import TwitchMessageEvent
from bot.commands.global_context import GlobalContext
from bot.towervote import TowerVoteKind, TowerVotes, parse_ballot
from tests.async_case import AsyncTestCase
from tests.test_channel_bugfixes import make_town, set_env


class Parsing(unittest.TestCase):
    def test_close_words(self):
        for words in ("close", "quit", "end", "stop", "vote close", " CLOSE ", "close now"):
            self.assertTrue(eventinfo.tower_closes(words), words)
        for words in ("", "leave", "rush stop", "rush", "climb", "closed"):
            self.assertFalse(eventinfo.tower_closes(words), words)

    def test_rush_stop_words(self):
        for words in ("rush stop", "rush end", "rush cancel", "rush off", "rush quit",
                      "bossrush stop", "vote rush stop", "Rush Stop"):
            self.assertTrue(eventinfo.tower_rush_stops(words), words)
        for words in ("rush", "rush 4", "rush info", "rush skip", "stop", "rush stop 4", ""):
            self.assertFalse(eventinfo.tower_rush_stops(words), words)

    def test_aliases_are_what_the_game_takes(self):
        for alias in eventinfo.tower_close_aliases():
            self.assertTrue(eventinfo.tower_closes(alias.removeprefix("tower ")), alias)
        for alias in eventinfo.tower_rush_stop_aliases():
            self.assertTrue(eventinfo.tower_rush_stops(alias.removeprefix("tower ")), alias)
        self.assertIn("tower rush stop", eventinfo.tower_rush_stop_aliases())
        self.assertIn("tower close", eventinfo.tower_close_aliases())

    def test_ballots(self):
        self.assertIs(parse_ballot("yes"), True)
        self.assertIs(parse_ballot(" YES! "), True)
        self.assertIs(parse_ballot("no."), False)
        for text in ("yes please", "nope", "y", "", None, "!yes"):
            self.assertIsNone(parse_ballot(text), text)


class Votes(unittest.TestCase):
    def test_starter_votes_yes_and_last_vote_counts(self):
        votes = TowerVotes()
        vote = votes.open(TowerVoteKind.RUSH_STOP, "1", "alice", "m1", now=0)
        self.assertEqual(vote.tally(), (1, 0))
        vote.cast("2", True)
        vote.cast("2", False)
        vote.cast("1", True)
        self.assertEqual(vote.tally(), (1, 1))

    def test_a_tie_fails_and_cools_down(self):
        votes = TowerVotes()
        vote = votes.open(TowerVoteKind.RESTART, "1", "alice", "m1", now=0)
        vote.cast("2", False)
        self.assertIs(votes.close(now=60), vote)
        self.assertFalse(vote.passed())
        self.assertIsNone(votes.vote)
        self.assertEqual(votes.cooldown_left(TowerVoteKind.RESTART, 61), towervote.FAIL_COOLDOWN_SECONDS - 1)
        self.assertEqual(votes.cooldown_left(TowerVoteKind.RUSH_STOP, 61), 0)

    def test_a_majority_passes_without_a_cooldown(self):
        votes = TowerVotes()
        vote = votes.open(TowerVoteKind.RUSH_STOP, "1", "alice", "m1", now=0)
        vote.cast("2", True)
        vote.cast("3", False)
        votes.close(now=60)
        self.assertTrue(vote.passed())
        self.assertEqual(votes.cooldown_left(TowerVoteKind.RUSH_STOP, 60), 0)


class Override(AsyncTestCase):
    """RavenBot's `tower_command` for `!tower close` and `!tower rush stop` never reaches the game."""

    def setUp(self):
        set_env(self, BOT_USER_ID="999")

    def town(self):
        town = make_town()
        town.record_user = mock.AsyncMock()
        town.record_sender_data = mock.AsyncMock()
        town.tower = {"step": 25, "allcleared": False}
        return town

    def ravenbot(self, arguments, platform_id="7"):
        sender = {"PlatformId": platform_id, "Username": "viewer", "DisplayName": "viewer", "Color": None}
        return {"Identifier": "tower_command", "CorrelationId": "msg1", "Sender": sender,
                "Content": json.dumps(arguments)}

    async def test_close_and_rush_stop_are_dropped(self):
        town = self.town()
        for arguments in ("close", "stop", "vote close", "rush stop", "bossrush cancel"):
            self.assertIsNone(await town.process_ravenbot_message(self.ravenbot(arguments), None), arguments)
        town.send_chat_message.assert_not_awaited()

    async def test_the_bots_own_rush_stop_goes_through(self):
        town = self.town()
        message = self.ravenbot("rush stop", platform_id="999")
        self.assertIs(await town.process_ravenbot_message(message, None), message)

    async def test_other_tower_commands_go_through(self):
        town = self.town()
        for arguments in ("", "leave", "rush 2", "rush info"):
            message = self.ravenbot(arguments)
            self.assertIs(await town.process_ravenbot_message(message, None), message, arguments)

    async def test_forced_command_is_sent_as_the_streamer(self):
        town = self.town()
        town.get_sender_data = mock.AsyncMock(return_value={
            "PlatformId": None, "Username": "town", "IsBroadcaster": False,
        })
        with mock.patch("bot.ravenfallchannel.send_to_server", new=mock.AsyncMock()) as to_server:
            await town.force_tower_command("rush stop", correlation_id="m1")
        connection, payload = to_server.await_args.args
        sent = json.loads(payload)
        self.assertEqual(connection, "rf_town")
        self.assertEqual(sent["Identifier"], "tower_command")
        self.assertEqual(json.loads(sent["Content"]), "rush stop")
        self.assertEqual(sent["CorrelationId"], "m1")
        self.assertTrue(sent["Sender"]["IsBroadcaster"])
        self.assertEqual(sent["Sender"]["PlatformId"], "1")


class FakeTown:
    def __init__(self):
        self.channel_name = "town1"
        self.channel_id = "2002"
        self.ravenbot_prefixes = ("!",)
        self.rush = True
        self.restarting = False
        self.players = [{"name": "alice", "intower": True}, {"name": "bob", "intower": False}]
        self.force_tower_command = mock.AsyncMock()
        self.send_tower_as = mock.AsyncMock()
        self.send_chat_message = mock.AsyncMock()

    def is_restarting(self):
        return self.restarting

    def tower_rush_running(self):
        return self.rush

    async def get_players(self, **_):
        return self.players


class Cog(AsyncTestCase):
    async def asyncSetUp(self):
        self.town = FakeTown()
        self.global_ctx = GlobalContext()
        self.global_ctx.ravenfall_manager = SimpleNamespace(
            get_channel=lambda channel_name=None, **_: self.town if channel_name == "town1" else None
        )
        self.event_manager = EventManager(self.global_ctx)
        self.event_manager.add_dispatcher(CommandDispatcher(prefix="!", dispatcher_id=Dispatcher.Command))
        await self.event_manager.add_cog(TowerVoteCog)
        self.cog: TowerVoteCog = self.event_manager.cogs["TowerVoteCog"]
        self.chat = mock.AsyncMock()
        self.now = 1000.0
        patcher = mock.patch.object(tower_vote.time, "monotonic", side_effect=lambda: self.now)
        patcher.start()
        self.addAsyncCleanup(self.stop_patch, patcher)
        delay = mock.patch.object(tower_vote, "REOPEN_DELAY_SECONDS", 0)
        delay.start()
        self.addCleanup(delay.stop)

    async def stop_patch(self, patcher):
        await self.cog.stop()
        patcher.stop()

    async def say(self, text, user="alice", roles=(UserRole.USER,), room="town1", msg_id="m1"):
        event = TwitchMessageEvent(
            platform=EventSource.Twitch, data=mock.Mock(), text=text, id=msg_id,
            author_login=user, author_name=user, author_id=user, author_roles=set(roles),
            room_name=room, room_id="2002", bot_user_login="bot", bot_user_name="bot", bot_user_id="bot",
            bot_twitch=mock.Mock(), channel_twitch=None, twitch_chat=self.chat,
        )
        self.chat.send_message.reset_mock()
        await self.event_manager.process_event(event)
        return [call.args[1] for call in self.chat.send_message.call_args_list]

    async def end_vote(self):
        """Lets the vote's timer run out at once."""
        self.now += towervote.VOTE_SECONDS
        self.chat.send_message.reset_mock()
        for task in list(self.cog._tasks):
            task.cancel()
        votes = self.cog.towns["2002"]
        vote = votes.vote
        self.assertIsNotNone(vote)
        msg = SimpleNamespace(send=self.chat_send)
        await self.cog._finish(self.town, votes, vote, msg)

    async def chat_send(self, text):
        await self.chat.send_message("town1", text)

    def sent(self):
        return [call.args[1] for call in self.chat.send_message.call_args_list]

    async def test_a_passed_vote_stops_the_rush(self):
        sent = await self.say("!tower rush stop")
        self.assertIn("wants to end the boss rush", sent[0])
        await self.say("yes", user="bob")
        await self.say("no", user="carol")
        await self.say("YES", user="dave")
        await self.end_vote()
        self.assertIn("passed (3 yes, 1 no)", self.sent()[0])
        self.town.force_tower_command.assert_awaited_once_with("rush stop", correlation_id="m1")

    async def test_a_tie_fails_and_cools_down(self):
        await self.say("!towerrushstop")
        await self.say("no", user="bob")
        await self.end_vote()
        self.assertIn("didn't pass (1 yes, 1 no)", self.sent()[0])
        self.town.force_tower_command.assert_not_awaited()
        sent = await self.say("!towerrushstop", user="carol")
        self.assertIn("Try again in 60 seconds", sent[0])
        self.assertIsNone(self.cog.towns["2002"].vote)
        self.now += towervote.FAIL_COOLDOWN_SECONDS
        sent = await self.say("!towerrushstop", user="carol")
        self.assertIn("wants to end the boss rush", sent[0])

    async def test_the_command_again_is_a_yes(self):
        await self.say("!towerrushstop")
        sent = await self.say("!tower rush end", user="bob")
        self.assertIn("2 yes, 0 no", sent[0])

    async def test_another_vote_waits(self):
        await self.say("!towerrushstop")
        sent = await self.say("!towerrestart", user="bob")
        self.assertIn("A vote to end the boss rush is on", sent[0])

    async def test_no_rush_no_vote(self):
        self.town.rush = False
        sent = await self.say("!towerrushstop")
        self.assertEqual(sent, ["No boss rush is on."])
        self.assertIsNone(self.cog._votes(self.town).vote)

    async def test_a_moderator_acts_at_once(self):
        await self.say("!tower stop", user="mod", roles=(UserRole.MODERATOR, UserRole.USER), msg_id="m9")
        self.town.force_tower_command.assert_awaited_once_with("close", correlation_id="m9")
        self.town.send_tower_as.assert_not_awaited()  # the mod isn't playing
        self.town.send_chat_message.assert_awaited_once()

    async def test_a_passed_restart_closes_and_reopens_for_the_starter(self):
        await self.say("!tower close")
        await self.say("yes", user="bob")
        await self.end_vote()
        self.town.force_tower_command.assert_awaited_once_with("close", correlation_id="m1")
        self.town.send_tower_as.assert_awaited_once_with("alice", "", correlation_id="m1")

    async def test_restart_needs_someone_in_the_tower(self):
        self.town.players = [{"name": "alice", "intower": False}]
        sent = await self.say("!towerrestart")
        self.assertEqual(sent, ["Nobody is in the tower."])

    async def test_ballots_without_a_vote_and_elsewhere_do_nothing(self):
        self.assertEqual(await self.say("yes"), [])
        await self.say("!towerrushstop")
        await self.say("no", user="bob", room="elsewhere")
        self.assertEqual(self.cog.towns["2002"].vote.tally(), (1, 0))

    async def test_the_bots_own_message_opens_no_vote(self):
        self.assertEqual(await self.say("!tower rush stop", user="bot"), [])
        self.assertIsNone(self.cog._votes(self.town).vote)


if __name__ == "__main__":
    unittest.main()
