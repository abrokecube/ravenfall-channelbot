"""The helpers' commands in towns the bot commands and in towns multichat does: in chat, over
HTTP (bot/server.py), from the scroll queue and around restarts."""

from __future__ import annotations

import asyncio
import json
import time
import unittest
from collections import deque
from types import SimpleNamespace
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from bot import ravenfallchannel, server
from bot.cogs import game
from bot.cogs.game import GameCog
from bot.cogs.helpers import HelpersCog
from bot.commands.bans import ALL_COMMANDS
from bot.commands.enums import UserRole
from bot.config import ChannelConfig, Settings, check_helper_settings
from bot.helpers import commands
from bot.helpers.actions import ActionResult, ScrollKind, ScrollOutcome, ScrollResult, multichat_scroll_use
from bot.helpers.registry import StockUnknown
from bot.models import RFChannelEvent
from bot.ravenfallchannel import QueuedScroll, ScrollType
from bot.ravenfallmanager import RFChannelManager
from tests.async_case import AsyncTestCase
from tests.fake_multichat import multichat_source
from tests.helper_case import HelperCogCase
from tests.shared_loc import shared_localization
from tests.test_channel_bugfixes import make_town, set_env
from tests.test_helper_actions import ActionsCase

ADMIN = {UserRole.ADMINISTRATOR}
TOKEN = "s3cret-token"
SCROLLS = {"Raid Scroll": 3, "Dungeon Scroll": 3, "Ferry Scroll": 3, "Tower Boss Scroll": 3, "Exp Multiplier Scroll": 99}


def fake_actions(**results) -> SimpleNamespace:
    """`HelperActions` that says yes to everything, or gives `results`."""
    names = ("sail_all", "raid_all", "join_all", "relog_random", "say", "join", "leave", "leave_random",
             "undo_leaves", "ask_multiplier")
    actions = {name: mock.AsyncMock(return_value=ActionResult(True, f"{name} done")) for name in names}
    used = ScrollResult(ScrollOutcome.USED, 1, "You have used it.", shown=True)
    actions |= {"use_scroll": mock.AsyncMock(return_value=used), "use_exp_scrolls": mock.AsyncMock(return_value=used),
                "exp_stock": mock.AsyncMock(return_value=(99, ""))}
    for name, result in results.items():
        actions[name].return_value = result
    return SimpleNamespace(**actions)


def make_channel(name="town1", channel_id="1", by="bot"):
    """A town where every command's checks pass. `by` is who commands its helpers."""
    channel = make_town()
    channel.channel_name, channel.channel_id, channel.helper_commands = name, channel_id, by
    channel.event = RFChannelEvent.NONE
    channel.restart_task = None
    channel.rfloc = shared_localization()
    channel.scroll_uses = deque()
    rows = {"multiplier": {"multiplier": 1, "duration": 0, "timeleft": 0}, "ferry": {"boost": {"isactive": False}}}
    channel.get_query = mock.AsyncMock(side_effect=lambda q, **_: rows.get(q.split()[-1]))
    channel.players = [{"name": "Viewer_1", "island": "Home"}]
    channel.get_players = mock.AsyncMock(side_effect=lambda **_: channel.players)
    channel.streamer_sender = mock.AsyncMock(return_value={"Username": name, "IsBroadcaster": True})
    channel._link = SimpleNamespace(
        hosted=False, send_to_game_and_wait=mock.AsyncMock(return_value={"success": True, "timeout": True}))
    return channel


def manager_of(*channels, **results) -> SimpleNamespace:
    source = multichat_source(scrolls={"channel": SCROLLS, "total": SCROLLS})
    mult = SimpleNamespace(multiplier=1)
    manager = SimpleNamespace(
        channels=list(channels), helper_source=source, helper_actions=fake_actions(**results), helpers=None,
        rfapi=SimpleNamespace(get_global_mult=mock.AsyncMock(return_value=mult)), middleman_connected=True,
        town_shutdown=SimpleNamespace(held=set()), game_updater=SimpleNamespace(holding_scrolls=False),
        get_channel=lambda channel_id=None, channel_name=None: next(
            (c for c in channels if channel_id == c.channel_id or channel_name == c.channel_name), None),
    )
    for channel in channels:
        channel.manager = manager
    return manager


class NoMultichat(AsyncTestCase):
    """Fails when anything sends multichat a command."""

    def forbid_multichat(self):
        for module in (game, ravenfallchannel):
            patcher = mock.patch.object(module, "send_multichat_command", mock.AsyncMock())
            send = patcher.start()
            self.addCleanup(patcher.stop)
            self.addCleanup(send.assert_not_called)


class CommandCase(NoMultichat):
    async def asyncSetUp(self):
        self.forbid_multichat()
        self.town = make_channel()
        self.manager = manager_of(self.town)
        self.actions = self.manager.helper_actions

    async def run_text(self, text) -> ActionResult:
        return await commands.run_command(self.town, text)


class RunCommand(CommandCase):
    async def test_each_command_reaches_its_action(self):
        for text, action in (
            ("?sailall", "sail_all"), ("?raidall", "raid_all"), ("?joinall", "join_all"), ("?resync", "relog_random"),
            ("?relog", "relog_random"), ("?RandRelog ", "relog_random"),
        ):
            with self.subTest(text):
                getattr(self.actions, action).reset_mock()
                self.assertEqual(await self.run_text(text), ActionResult(True, f"{action} done"))
                getattr(self.actions, action).assert_awaited_once_with(self.town)

    async def test_scrolls(self):
        for text, kind in (("?rs", "RAID"), ("?ds", "DUNGEON"), ("?fs", "FERRY"), ("?ts", "TOWER")):
            self.assertTrue((await self.run_text(text)).ok)
            self.assertEqual(self.actions.use_scroll.await_args.args, (self.town, ScrollKind[kind]))
        self.assertTrue((await self.run_text("?exps")).ok)
        self.assertEqual(self.actions.use_exp_scrolls.await_args.args, (self.town, 99))
        self.assertIn("3 Raid Scrolls", (await self.run_text("?scrolls")).message)

    async def test_exp_scrolls_need_enough(self):
        self.assertIn("99 scrolls are needed", (await self.run_text("?exps 5")).message)
        self.assertIn("Usage", (await self.run_text("?exps many")).message)
        self.actions.exp_stock.return_value = (4, "The game is restarting.")
        result = await self.run_text("?exps")
        self.assertIn("stock: 4, required: 99", result.message)
        self.assertIn("The game is restarting.", result.message)
        self.actions.exp_stock.return_value = (0, "")
        self.assertIn("out of exp", (await self.run_text("?exps")).message)
        self.actions.use_exp_scrolls.assert_not_awaited()

    async def test_unused_scrolls_are_not_ok(self):
        for outcome in (ScrollOutcome.UNKNOWN, ScrollOutcome.BLOCKED, ScrollOutcome.NONE_LEFT):
            self.actions.use_scroll.return_value = ScrollResult(outcome, message="no")
            self.assertEqual(await self.run_text("?rs"), ActionResult(False, "no"))

    async def test_the_same_checks_as_chat(self):
        self.town.event = RFChannelEvent.RAID
        self.assertEqual((await self.run_text("?ds")).message, "There is currently an active raid")
        self.town.event = RFChannelEvent.NONE
        self.town.restart_task = SimpleNamespace(finished=lambda: False, get_time_left=lambda: 30)
        for text in ("?rs", "?ds", "?ts"):
            self.assertEqual((await self.run_text(text)).message, "Ravenfall will restart soon")
        self.town.restart_task = None
        self.town.scroll_queue.append(object())
        self.assertIn("in the queue", (await self.run_text("?rs")).message)
        self.actions.use_scroll.assert_not_awaited()

    async def test_unknown_stock_is_not_zero(self):
        self.manager.helper_source = SimpleNamespace(scroll_counts=mock.AsyncMock(side_effect=StockUnknown("down")))
        self.assertIn("Could not get", (await self.run_text("?rs")).message)

    async def test_say(self):
        for text, said, login in (
            ("?say !multiplier", "!multiplier", None), ("?say -as:Some_One !sail heim", "!sail heim", "Some_One"),
            ("?say -u=x !a -as:b", "!a -as:b", "x"),
        ):
            await self.run_text(text)
            self.assertEqual(self.actions.say.await_args.args, (self.town, said, login))
        self.assertFalse((await self.run_text("?say")).ok)

    async def test_refused_texts(self):
        for text in ("?sailall\n?raidall", "?dance", "sailall", "!sailall", "?sailall now", "?helper add x", "?", ""):
            with self.subTest(text):
                self.assertFalse((await self.run_text(text)).ok)
        self.actions.sail_all.assert_not_awaited()

    async def test_a_multichat_town_is_refused(self):
        self.town.helper_commands = "multichat"
        result = await self.run_text("?sailall")
        self.assertFalse(result.ok)
        self.assertIn("still uses multichat", result.message)
        self.actions.sail_all.assert_not_awaited()

    async def test_town_desync(self):
        source = SimpleNamespace(town_desyncs=mock.AsyncMock(return_value={"1": 2.5}), desync_read_at=time.time() - 60)
        self.manager.helper_source = source
        for text in ("?towndesync", "?desync"):
            self.assertRegex((await self.run_text(text)).message, r"2\.5 s\. Updated 1m")
        source.town_desyncs.return_value = {}
        self.assertFalse((await self.run_text("?desync")).ok)


class Sail(CommandCase):
    """`?sail`, sent as the streamer for anyone in the town."""

    @property
    def sent(self) -> list[dict]:
        return [json.loads(c.args[0]) for c in self.town.link.send_to_game_and_wait.await_args_list]

    async def test_sends_as_the_streamer_and_silence_is_success(self):
        result = await self.run_text("?sail @viewer_1 Heim")
        self.assertEqual(result, ActionResult(True, "Sent viewer_1 to Heim."))
        (message,) = self.sent
        self.assertEqual(message["Identifier"], "ferry_travel")
        self.assertEqual(json.loads(message["Content"]), "heim viewer_1")
        self.assertTrue(message["Sender"]["IsBroadcaster"])

    async def test_refused_before_it_is_sent(self):
        for text, reason in (
            ("?sail viewer_1", "Usage"), ("?sail viewer_1 nowhere", "nowhere"), ("?sail nobody heim", "not in"),
            ("?sail a;b heim", "not a player"),
        ):
            result = await self.run_text(text)
            self.assertFalse(result.ok)
            self.assertIn(reason, result.message)
        self.town.players[0]["indungeon"] = True
        self.assertIn("can't leave", (await self.run_text("?sail viewer_1 heim")).message)
        self.town.players = None
        self.assertIn("isn't answering", (await self.run_text("?sail viewer_1 heim")).message)
        self.assertEqual(self.sent, [])

    async def test_already_there(self):
        self.assertTrue((await self.run_text("?sail viewer_1 home")).ok)
        self.assertEqual(self.sent, [])

    async def test_the_games_refusal_is_the_answer(self):
        def answers(fmt, *args):
            self.town.link.send_to_game_and_wait.return_value = {
                "success": True, "timeout": False, "responses": [{"Format": fmt, "Args": list(args)}]}
        answers("You are not currently playing. Use !join to start playing!")
        self.assertIn("streamer's own character", (await self.run_text("?sail viewer_1 heim")).message)
        answers("Something about {name}", "x")
        self.assertEqual(await self.run_text("?sail viewer_1 heim"), ActionResult(False, "Something about x"))
        self.town.link.send_to_game_and_wait.return_value = {"success": False}
        self.assertFalse((await self.run_text("?sail viewer_1 heim")).ok)


class ChatCommands(HelperCogCase, NoMultichat):
    cog_classes = (HelpersCog, GameCog)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.town = make_channel()
        self.other = make_channel("other", "2", by="multichat")
        self.manager = manager_of(self.town, self.other)
        self.actions = self.manager.helper_actions
        self.global_ctx.ravenfall_manager = self.manager
        self.rf.mult.multiplier = 1

    async def test_admins_only(self):
        self.forbid_multichat()
        for text, action in (("?sailall", "sail_all"), ("?raidall", "raid_all"), ("?joinall", "join_all"),
                             ("?say -as:x !ping", "say")):
            with self.subTest(text):
                await self.dispatch(text)
                getattr(self.actions, action).assert_not_awaited()
                self.assertIn(f"{action} done", await self.dispatch_joined(text, roles=ADMIN))
        self.assertEqual(self.actions.say.await_args.args, (self.town, "!ping", "x"))

    async def test_silent_in_multichat_towns(self):
        self.town.helper_commands = "multichat"
        for text in ("?sailall", "?raidall", "?joinall", "?say !ping", "?resync", "?relog", "?randrelog", "?towndesync"):
            for roles in (None, ADMIN):
                self.assertEqual(await self.dispatch(text, roles=roles), [], text)

    async def test_resync_is_for_everyone_with_a_cooldown(self):
        self.assertIn("relog_random done", await self.dispatch_joined("?resync"))
        self.assertIn("cooldown", await self.dispatch_joined("?relog", user="someone", user_id="7"))
        self.actions.relog_random.assert_awaited_once()

    async def test_failures_are_shown_and_shown_ones_are_not_repeated(self):
        self.actions.sail_all.return_value = ActionResult(False, "The game is restarting.")
        self.assertIn("The game is restarting.", await self.dispatch_joined("?sailall", roles=ADMIN))
        self.actions.say.return_value = ActionResult(False, "x", shown=True)
        self.assertEqual(await self.dispatch("?say !ping", roles=ADMIN), [])

    async def test_bans_apply(self):
        ban = SimpleNamespace(target=ALL_COMMANDS, expires_at=None)
        with mock.patch.object(self.global_ctx.command_bans, "find", return_value=ban):
            await self.dispatch("?resync")
        self.actions.relog_random.assert_not_awaited()

    async def test_scroll_commands_use_the_bot(self):
        self.forbid_multichat()
        for text, kind in (("!rs", "RAID"), ("?ds", "DUNGEON"), ("!fs", "FERRY"), ("!ts", "TOWER")):
            self.assertEqual(await self.dispatch(text), [])  # chat has it already
            self.assertEqual(self.actions.use_scroll.await_args.args, (self.town, ScrollKind[kind]))
        self.actions.use_scroll.return_value = ScrollResult(ScrollOutcome.UNKNOWN, message="It may have been used.")
        self.assertIn("It may have been used.", await self.dispatch_joined("!rs"))

    async def test_exp_scrolls_say_how_it_went(self):
        self.forbid_multichat()
        self.actions.use_exp_scrolls.return_value = ScrollResult(
            ScrollOutcome.UNKNOWN, used=40, message="Used 40 exp scrolls, maybe 10 more.", uncertain=10)
        said = await self.dispatch("!exps")
        self.assertIn("Using 99 exp scrolls", said[0])
        self.assertIn("maybe 10 more", said[1])

    async def test_multichat_towns_as_before(self):
        send = mock.AsyncMock()
        with mock.patch.object(game, "send_multichat_command", send):
            for text in ("rs", "ds", "fs"):
                self.assertEqual(await self.dispatch(f"!{text} -c=other"), [])
                self.assertEqual(send.await_args.args, (f"?{text}", "0", "", "2", "other"))
        self.actions.use_scroll.assert_not_awaited()

    async def test_multichat_exp_scrolls_leave_out_the_bots_towns(self):
        send = mock.AsyncMock()
        with mock.patch.object(game, "send_multichat_command", send):
            self.assertIn("out of exp", await self.dispatch_joined("!exps -c=other"))
            self.town.helper_commands = "multichat"
            self.assertEqual(await self.dispatch("!exps -c=other"), [])
        send.assert_awaited_once_with("?exps 99", "0", "", "2", "other")

    async def test_helper_join_and_leave(self):
        def char(index, town_id):
            return SimpleNamespace(twitch_id="50", login="mate", index=index, town_id=town_id)
        chars = [char(1, "2"), char(2, "1")]
        account = SimpleNamespace(twitch_id="50", login="mate")
        self.manager.helpers = SimpleNamespace(
            loaded=True, characters=lambda: chars, account=lambda a: account if a in ("mate", "50") else None)
        self.assertIn("permission", await self.dispatch_joined("!helper join mate"))
        await self.dispatch("!helper join @Mate", roles=ADMIN)
        self.assertEqual(self.actions.join.await_args.args, (chars[1], self.town))
        await self.dispatch("!helper join mate 1 -c=town1", roles=ADMIN)
        self.assertEqual(self.actions.join.await_args.args, (chars[0], self.town))
        self.actions.join.reset_mock()
        for text, reason in (("join mate 1 -c=other", "multichat"), ("join mate 3", "no character 3"),
                             ("join nobody", "not a helper"), ("leave mate 1", "multichat")):
            self.assertIn(reason, await self.dispatch_joined(f"!helper {text}", roles=ADMIN))
        self.actions.join.assert_not_awaited()
        self.actions.leave.assert_not_awaited()
        await self.dispatch("!helper leave mate", roles=ADMIN)
        self.actions.leave.assert_awaited_once_with(chars[1])


class Http(NoMultichat):
    async def asyncSetUp(self):
        self.forbid_multichat()
        set_env(self, HELPER_COMMAND_TOKEN=TOKEN)
        self.town, self.other = make_channel(), make_channel("other", "2", by="multichat")
        self.manager = manager_of(self.town, self.other)
        with mock.patch.object(server, "MetricsManager"):
            endpoints = server.SomeEndpoints(self.manager, None)
        self.client = TestClient(TestServer(endpoints.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, body, token=TOKEN, scheme="Bearer") -> tuple[int, dict]:
        headers = {} if token is None else {"Authorization": f"{scheme} {token}"}
        data = body if isinstance(body, (str, bytes)) else json.dumps(body)
        async with self.client.post("/helpers/command", data=data, headers=headers) as r:
            answer = await r.json()
            self.assertEqual(set(answer), {"ok", "message"})
            return r.status, answer

    async def test_runs_a_command(self):
        with self.assertLogs(server.LOGGER, "INFO") as logs:
            status, answer = await self.post({"channel_id": "1", "text": "?sailall"})
        self.assertEqual((status, answer), (200, {"ok": True, "message": "sail_all done"}))
        self.assertNotIn(TOKEN, "".join(logs.output))

    async def test_a_multichat_town_is_not_ok(self):
        status, answer = await self.post({"channel_id": "2", "text": "?sailall"})
        self.assertEqual((status, answer["ok"]), (200, False))
        self.assertIn("multichat", answer["message"])

    async def test_the_token(self):
        body = {"channel_id": "1", "text": "?sailall"}
        for token, scheme in ((None, ""), ("wrong", "Bearer"), ("", "Bearer"), (TOKEN, "Basic"), ("s\u00e9c", "Bearer")):
            self.assertEqual((await self.post(body, token, scheme))[0], 401)
        # Before anything is said about the request
        self.assertEqual((await self.post("nonsense", "wrong"))[0], 401)
        set_env(self, HELPER_COMMAND_TOKEN="")
        for token in (TOKEN, "", None):
            self.assertEqual((await self.post(body, token))[0], 403)
        self.manager.helper_actions.sail_all.assert_not_awaited()

    async def test_bad_requests(self):
        for body in ("nonsense", b"\xff\xfe\x00", "[]", "null", {}, {"channel_id": "1"}, {"channel_id": 1, "text": "?rs"},
                     {"channel_id": "1", "text": " "}, {"channel_id": "1", "text": "?say " + "x" * 5000}):
            with self.subTest(str(body)[:40]):
                self.assertEqual((await self.post(body))[0], 400)
        self.assertEqual((await self.post({"channel_id": "9", "text": "?rs"}))[0], 404)

    async def test_a_crash_is_not_ok(self):
        self.manager.helper_actions.sail_all.side_effect = RuntimeError("boom")
        with self.assertLogs(server.LOGGER, "ERROR"):
            status, answer = await self.post({"channel_id": "1", "text": "?sailall"})
        self.assertEqual((status, answer["ok"]), (200, False))
        self.assertNotIn("boom", answer["message"])

    async def test_a_slow_command_goes_on_after_the_answer(self):
        go, finished = asyncio.Event(), asyncio.Event()

        async def slow(_channel):
            await go.wait()
            finished.set()
            return ActionResult(True, "late")

        self.manager.helper_actions.join_all.side_effect = slow
        with mock.patch.object(server, "COMMAND_ANSWER_SECONDS", 0.01):
            _, answer = await self.post({"channel_id": "1", "text": "?joinall"})
        self.assertIn("Still working", answer["message"])
        go.set()
        await asyncio.wait_for(finished.wait(), 5)

    async def test_towns(self):
        self.manager.helper_source = SimpleNamespace(
            town_desyncs=mock.AsyncMock(return_value={"1": 1.5}), desync_read_at=1766000000.0,
            item_counts=mock.AsyncMock(return_value={"2": 7}))
        async with self.client.get("/helpers/towns") as r:
            self.assertEqual(await r.json(), {
                "towns": {"1": {"desync_s": 1.5, "item_count": None}, "2": {"desync_s": None, "item_count": 7}},
                "last_updated": 1766000000.0,
            })

    async def test_towns_with_nothing_known(self):
        self.manager.helper_source = SimpleNamespace(
            town_desyncs=mock.AsyncMock(side_effect=StockUnknown("down")), desync_read_at=None,
            item_counts=mock.AsyncMock(side_effect=RuntimeError("bug")))
        unknown = {"desync_s": None, "item_count": None}
        with self.assertLogs(server.LOGGER):
            async with self.client.get("/helpers/towns") as r:
                self.assertEqual(await r.json(), {"towns": {"1": unknown, "2": unknown}, "last_updated": None})


class Queue(NoMultichat):
    async def asyncSetUp(self):
        self.forbid_multichat()
        self.town = make_channel()
        self.town.update_events_routine_first_iteration = False
        self.town.scroll_stock_unknown = False
        self.town.scroll_queue_failures = 0
        self.town.scroll_queue_hold_until = 0.0
        self.town.events_known, self.town.events_answered_at = True, 0.0
        self.entry = QueuedScroll(ScrollType.RAID, None, None, "5", 12)
        self.town.scroll_queue.append(self.entry)
        self.credits = mock.AsyncMock()
        self.on_sleep = lambda: None
        real_sleep = asyncio.sleep

        async def sleep(_seconds):
            self.on_sleep()
            await real_sleep(0)

        for patcher in (
            mock.patch.object(ravenfallchannel.db_utils, "add_credits", self.credits),
            mock.patch.object(ravenfallchannel, "get_async_session", mock.MagicMock()),
            mock.patch("asyncio.sleep", sleep),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def tick(self, *outcomes) -> None:
        results = [o if isinstance(o, Exception) else ScrollResult(o, message="why") for o in outcomes]
        self.use = manager_of(self.town).helper_actions.use_scroll
        self.use.side_effect = results
        for _ in outcomes:
            await self.town.scroll_queue_routine._coro(self.town)
            self.town.scroll_queue_hold_until = 0.0

    async def test_used(self):
        await self.tick(ScrollOutcome.USED)
        self.use.assert_awaited_once_with(self.town, ScrollKind.RAID)
        self.assertEqual(len(self.town.scroll_queue), 0)
        self.credits.assert_not_awaited()
        self.assertIsNone(self.town.scroll_in_use)

    async def test_none_left_refunds(self):
        await self.tick(ScrollOutcome.NONE_LEFT)
        self.assertEqual(len(self.town.scroll_queue), 0)
        self.credits.assert_awaited_once()
        self.assertIn("Out of raid scrolls", self.town.send_chat_message.await_args.args[0])

    async def test_blocked_keeps_the_entry_until_the_failure_limit(self):
        await self.tick(*[ScrollOutcome.BLOCKED] * (ravenfallchannel.MAX_SCROLL_QUEUE_FAILURES - 1))
        self.assertEqual(list(self.town.scroll_queue), [self.entry])
        self.credits.assert_not_awaited()
        await self.tick(ScrollOutcome.BLOCKED)
        self.assertEqual(len(self.town.scroll_queue), 0)
        self.credits.assert_awaited_once()

    async def test_blocked_waits_before_the_next_try(self):
        manager = manager_of(self.town, use_scroll=ScrollResult(ScrollOutcome.BLOCKED))
        for _ in range(3):
            await self.town.scroll_queue_routine._coro(self.town)
        manager.helper_actions.use_scroll.assert_awaited_once()

    async def test_waits_for_helpers_that_are_not_in_the_game(self):
        absent = ScrollResult(ScrollOutcome.BLOCKED, message="why", absent=True)
        manager = manager_of(self.town, use_scroll=absent)
        for _ in range(ravenfallchannel.MAX_SCROLL_QUEUE_FAILURES + 2):
            await self.town.scroll_queue_routine._coro(self.town)
            self.assertGreater(self.town.scroll_queue_hold_until, time.monotonic())
            self.town.scroll_queue_hold_until = 0.0
        self.assertEqual((list(self.town.scroll_queue), self.town.scroll_queue_failures), ([self.entry], 0))
        self.credits.assert_not_awaited()
        self.town.send_chat_message.assert_awaited_once()  # and it says so once
        self.assertIn("aren't in the game", self.town.send_chat_message.await_args.args[0])

        manager.helper_actions.use_scroll.return_value = ScrollResult(ScrollOutcome.BLOCKED, message="why")
        await self.town.scroll_queue_routine._coro(self.town)
        self.assertEqual((self.town.scroll_queue_failures, self.town.scroll_helpers_absent), (1, False))

    async def test_unknown_with_the_event_is_used(self):
        def loaded():
            self.town.event = RFChannelEvent.RAID
        self.on_sleep = loaded
        await self.tick(ScrollOutcome.UNKNOWN)
        self.assertEqual(len(self.town.scroll_queue), 0)
        self.credits.assert_not_awaited()

    async def test_unknown_without_the_event_is_refunded_and_never_sent_again(self):
        def answered():
            self.town.events_answered_at = time.monotonic() + 1
        for outcome in (ScrollOutcome.UNKNOWN, RuntimeError("bug")):
            for answer in (answered, lambda: None):  # the game answers, or never does
                with self.subTest(outcome=outcome, answer=answer):
                    self.town.scroll_queue = deque([self.entry])
                    self.town.events_answered_at = 0.0
                    self.credits.reset_mock()
                    self.on_sleep = answer
                    await self.tick(outcome)
                    self.use.assert_awaited_once()
                    self.assertEqual(len(self.town.scroll_queue), 0)
                    self.credits.assert_awaited_once()
                    self.assertIn("didn't say", self.town.send_chat_message.await_args.args[0])

    async def test_the_entry_in_use_is_not_refunded_meanwhile(self):
        waiting = QueuedScroll(ScrollType.RAID, None, None, "5", 12)

        async def use(*_):
            self.town.scroll_queue.append(waiting)
            await self.town.remove_scrolls_from_queue(0)
            return ScrollResult(ScrollOutcome.USED)

        manager_of(self.town).helper_actions.use_scroll.side_effect = use
        await self.town.scroll_queue_routine._coro(self.town)
        self.assertEqual(len(self.town.scroll_queue), 0)
        self.credits.assert_awaited_once()


class Restarts(NoMultichat):
    async def asyncSetUp(self):
        self.town = make_channel()
        self.manager = manager_of(self.town)
        self.actions = self.manager.helper_actions
        self.town.fetch_all_training = mock.AsyncMock(return_value=True)

    async def test_a_helper_leaves(self):
        self.forbid_multichat()
        await self.town._ravenfall_pre_restart()
        self.actions.leave_random.assert_awaited_once_with(self.town)

    async def test_a_failing_leave_does_not_break_the_restart(self):
        self.actions.leave_random.side_effect = RuntimeError("bug")
        with self.assertLogs(ravenfallchannel.logger, "ERROR"):
            await self.town._ravenfall_pre_restart()

    async def test_a_slow_leave_is_not_waited_for_nor_cut_off(self):
        go, finished = asyncio.Event(), asyncio.Event()

        async def slow(_channel):
            await go.wait()
            finished.set()
            return ActionResult(True)

        self.actions.leave_random.side_effect = slow
        with mock.patch.object(ravenfallchannel, "HELPER_LEAVE_WAIT", 0.01):
            await asyncio.wait_for(self.town._ravenfall_pre_restart(), 5)
        self.assertFalse(finished.is_set())
        go.set()
        await asyncio.wait_for(finished.wait(), 5)

    async def test_they_come_back_after(self):
        self.forbid_multichat()
        self.manager.middleman_connected = False
        self.town.get_query = mock.AsyncMock(return_value={"players": 2})
        real_sleep = asyncio.sleep
        with mock.patch("asyncio.sleep", lambda _s: real_sleep(0)):
            await self.town._ravenfall_post_restart()
        self.actions.undo_leaves.assert_awaited_once_with(self.town)

    async def test_the_routines_ask_the_bots_helpers(self):
        self.forbid_multichat()
        await self.town.relog_helper()
        await self.town.ask_multiplier()
        self.actions.relog_random.assert_awaited_once()
        self.actions.ask_multiplier.assert_awaited_once()

    async def test_nothing_falls_back_to_chat(self):
        self.forbid_multichat()
        with self.assertLogs(ravenfallchannel.logger, "ERROR"):
            await self.town.multichat("?resync")
        self.town.send_chat_message.assert_not_awaited()

    async def test_multichat_towns_as_before(self):
        self.town.helper_commands = "multichat"
        send = mock.AsyncMock(return_value={"status": 200})
        with mock.patch.object(ravenfallchannel, "send_multichat_command", send):
            await self.town._ravenfall_pre_restart()
            await self.town.relog_helper()
            await self.town.ask_multiplier()
        sent = [c.kwargs["text"] for c in send.await_args_list]
        self.assertEqual(sent, ["?randleave", "?resync", "?say !multiplier"])
        self.actions.leave_random.assert_not_awaited()


class MultichatUse(ActionsCase):
    """Scrolls multichat uses come off the registry's count when the game says whose."""

    def use(self, fmt, *args, **to):
        message = {"Format": fmt, "Args": list(args), "Recipent": to}
        multichat_scroll_use(self.registry, "1", shared_localization().identify_string(fmt), message)

    async def test_found_by_character_or_account(self):
        char = self.add("one", "11", raid=3, exp=9)
        self.use("You have used a Raid Scroll.", CharacterId=char.char_id)
        self.assertEqual(self.stock(char.char_id, "raid"), 2)
        self.use("You have used a Raid Scroll.", Platform="twitch", PlatformId="11")
        self.assertEqual(self.stock(char.char_id, "raid"), 1)
        self.use(
            "You have used {scrollCount} Exp Multiplier Scrolls. The multiplier is now at {multiplier}.", "4", "5",
            CharacterId=char.char_id)
        self.assertEqual(self.stock(char.char_id, "exp"), 5)

    async def test_left_to_the_next_read_when_it_cannot_be_known(self):
        chars = [self.add("one", "11", index=i, raid=3) for i in (1, 2)]
        self.use("You have used a Raid Scroll.", Platform="twitch", PlatformId="11")  # which of the two?
        self.use("You have used a Raid Scroll.", Platform="twitch", PlatformId="99")
        self.use("You have used a Raid Scroll.")
        self.assertEqual([self.stock(c.char_id, "raid") for c in chars], [3, 3])


class Startup(AsyncTestCase):
    async def test_without_a_multichat_address_when_all_is_switched(self):
        env = {"HELPER_REGISTRY_ENABLED": "1", "HELPER_READS": "registry",
               "MULTICHAT_COMMAND_SERVER_HOST": "", "MULTICHAT_COMMAND_SERVER_PORT": ""}
        set_env(self, **env)
        check_helper_settings(Settings.from_env(env), [ChannelConfig.from_dict({
            "channel_id": "1", "channel_name": "town1", "rf_query_url": "http://x", "helper_commands": "bot"})])
        manager = RFChannelManager([], None, mock.Mock(), {})
        self.assertIsNotNone(manager.helper_actions)
        self.assertIsNone(manager.helper_comparison)
        self.assertEqual(manager.helper_source.name, "registry")

    async def test_no_actions_without_the_registry(self):
        set_env(self, HELPER_REGISTRY_ENABLED="0")
        self.assertIsNone(RFChannelManager([], None, mock.Mock(), {}).helper_actions)

    async def test_a_failed_restore_is_only_logged(self):
        restore = mock.AsyncMock(side_effect=RuntimeError("bug"))
        manager = SimpleNamespace(helper_actions=SimpleNamespace(restore_leavers=restore))
        with self.assertLogs("bot.ravenfallmanager", "ERROR"):
            await RFChannelManager.restore_leavers_routine._coro(manager)


if __name__ == "__main__":
    unittest.main()
