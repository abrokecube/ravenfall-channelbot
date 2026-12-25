"""Run with: python -m unittest tests.test_channel_bugfixes

The game, RavenBot and the middleman are faked. Messages to the message processor
use the exact keys that the Go middleman sends.
"""

import asyncio
import json
import os
import tempfile
import time
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from twitchAPI.chat import ChatMessage

from bot import middleman, multichat_command, ravenfallchannel
from bot.cogs import info
from bot.clients import query
from bot.clients.query import QueryClient
from bot.config import get_settings
from bot.messageprocessor import MessageMetadata, MessageProcessor
from bot.models import QueuedScroll, RFChannelSubEvent, ScrollType
from bot.chatmessage import TownMessage
from bot.ravenfallchannel import RFChannel
from bot.ravenfallmanager import RFChannelManager
from bot.townlink import TownLink
from database import utils as db_utils
from database.models import Base
from tests.shared_loc import shared_localization
from tests.async_case import AsyncTestCase
from tests.fake_chat import ready_chat
from tests.fake_multichat import multichat_source, scroll_data


real_sleep = asyncio.sleep


async def fast_sleep(_seconds: float):
    await real_sleep(0.001)


def set_env(test: unittest.TestCase, **values: str):
    """Sets environment variables for one test, with settings to match."""
    patcher = mock.patch.dict(os.environ, values)
    patcher.start()
    test.addCleanup(patcher.stop)
    test.addCleanup(get_settings.cache_clear)
    get_settings.cache_clear()


def make_town() -> RFChannel:
    town = RFChannel.__new__(RFChannel)
    town.manager = SimpleNamespace(
        middleman_connected=True,
        chat=ready_chat(),
        twitches={},
        game_updater=SimpleNamespace(
            holding_restarts=False,
            holding_scrolls=False,
            blocks_restart=lambda *_args, **_kwargs: False,
            note_version=lambda *_args: None,
        ),
        town_shutdown=SimpleNamespace(held=set()),
        ravenbot_start_lock=asyncio.Lock(),
    )
    town.channel_name = "town"
    town.sandboxie_box = "box"
    town.checked_ravenbot = True
    town.channel_id = "1"
    town.middleman_connection_id = "rf_town"
    town.monitoring_paused = False
    town.is_monitoring = False
    town.current_monitor = None
    town.restart_timeout = 0.05
    town.channel_restart_lock = asyncio.Lock()
    town.channel_post_restart_lock = asyncio.Lock()
    town.ravenbot_restart_attempts = {"count": 0, "last_attempt": 0}
    town.ravenbot_prefixes = ("!",)
    town.sub_event = RFChannelSubEvent.NONE
    town.scroll_queue = deque()
    town.scroll_in_use = None
    town.ravenbot_fallback = None
    town.send_chat_message = mock.AsyncMock()
    town.restart_ravenbot = mock.AsyncMock()
    town.save_scroll_queue = mock.AsyncMock()
    town.monitor_ravenfall_command = mock.AsyncMock()
    town.first_time_joiner = mock.AsyncMock()
    town.twitch_message_waiter = SimpleNamespace(process_message=mock.AsyncMock())
    town.ravenbot_waiter = SimpleNamespace(wait_for_message=mock.AsyncMock(return_value=None))
    return town


def chat_message(text: str, first: bool = False):
    return SimpleNamespace(
        text=text,
        first=first,
        id="message-id",
        user=SimpleNamespace(id="5", name="viewer"),
    )


class ProcessorWireFormat(AsyncTestCase):
    async def asyncSetUp(self):
        self.processor = MessageProcessor()
        self.seen: list[MessageMetadata] = []
        self.reply = {"message": {"Identifier": "changed"}}

        async def callback(_message, metadata, _client):
            self.seen.append(metadata)
            return self.reply

        self.processor.add_message_callback(callback)

    async def send(self):
        wrapper = {
            "source": "CLIENT",
            "clientAddr": "127.0.0.1:1",
            "serverAddr": "127.0.0.1:2",
            "connectionId": "rf_town",
            "correlationId": "rf_town_123",
            "isApi": True,
            "timestamp": "2026-11-06T00:00:00Z",
            "originalMessage": {"Identifier": "join"},
            "message": {"Identifier": "join"},
        }
        response = await self.processor.process_message(json.dumps(wrapper), mock.Mock())
        return json.loads(response)

    async def test_reads_the_middleman_keys(self):
        await self.send()
        metadata = self.seen[0]
        self.assertEqual(metadata.connection_id, "rf_town")
        self.assertEqual(metadata.correlation_id, "rf_town_123")
        self.assertTrue(metadata.is_api)

    async def test_reply_can_be_matched_by_the_middleman(self):
        response = await self.send()
        self.assertEqual(response["correlationId"], "rf_town_123")
        self.assertEqual(response["message"], {"Identifier": "changed"})

    async def test_block_can_be_matched_by_the_middleman(self):
        self.reply = {"block": True}
        response = await self.send()
        self.assertIs(response["block"], True)
        self.assertEqual(response["correlationId"], "rf_town_123")

    async def test_older_middlemen_still_work(self):
        wrapper = {"source": "CLIENT", "connection_id": "rf_town", "correlation_id": "old", "message": {"a": 1}}
        response = json.loads(await self.processor.process_message(json.dumps(wrapper), mock.Mock()))
        self.assertEqual(self.seen[0].connection_id, "rf_town")
        self.assertEqual(response["correlation_id"], "old")


class Manager(AsyncTestCase):
    def make_manager(self, town=None):
        manager = RFChannelManager.__new__(RFChannelManager)
        manager.channels = [town] if town else []
        manager.channel_id_to_channel = {}
        manager.started = True
        manager.middleman_connected = True
        manager.middleman_enabled = True
        manager.middleman_processor_server_client_count = 1
        return manager

    async def handle(self, out_message):
        town = SimpleNamespace(
            middleman_connection_id="rf_town",
            link=TownLink("rf_town"),
            event_ravenbot_message=mock.AsyncMock(),
            process_ravenbot_message=mock.AsyncMock(return_value=out_message),
        )
        metadata = MessageMetadata(source="CLIENT", connection_id="rf_town")
        return await self.make_manager(town).handle_processor_message({"Identifier": "x"}, metadata, mock.Mock())

    async def test_none_blocks_the_message(self):
        self.assertEqual(await self.handle(None), {"block": True})

    async def test_block_envelope_is_not_forwarded(self):
        self.assertEqual(await self.handle({"block": True}), {"block": True})

    async def test_normal_message_is_forwarded(self):
        self.assertEqual(await self.handle({"Identifier": "y"}), {"message": {"Identifier": "y"}})

    async def test_chat_is_ignored_before_start(self):
        town = SimpleNamespace(channel_id="1", event_twitch_message=mock.AsyncMock())
        manager = self.make_manager(town)
        message = SimpleNamespace(room=SimpleNamespace(room_id="1"))
        manager.started = False
        await manager.event_twitch_message(message)
        town.event_twitch_message.assert_not_awaited()
        manager.started = True
        await manager.event_twitch_message(message)
        town.event_twitch_message.assert_awaited_once()

    async def test_disconnect_falls_back_to_chat_monitoring(self):
        manager = self.make_manager()
        await manager.on_processor_disconnect(mock.Mock())
        self.assertFalse(manager.middleman_connected)

    async def test_desync_check_survives_multichat_being_down(self):
        manager = self.make_manager()
        manager.helper_source = multichat_source()
        with self.assertLogs("bot.helpers.source", "ERROR"):
            self.assertEqual(await manager.get_desync_info(), {})

    async def test_desync_and_item_counts_by_the_towns_names(self):
        manager = self.make_manager()
        manager.channel_id_to_channel = {"1": SimpleNamespace(channel_name="town")}
        now = time.time()
        manager.helper_source = multichat_source(
            desync={"towns": {"1": 4.5, "other": 2}, "last_updated": now}, item_counts={"towns": {"1": 70, "None": 5}},
        )
        self.assertEqual(await manager.get_desync_info(), {"town": 4.5})
        self.assertEqual(await manager.get_total_item_count(), {"town": 70})
        manager.helper_source = multichat_source(desync={"towns": {"1": 4.5}, "last_updated": now - 301})
        self.assertEqual(await manager.get_desync_info(), {})


class ChatHandling(AsyncTestCase):
    async def test_bare_prefix_is_ignored(self):
        await make_town().event_twitch_message(chat_message("!", first=True))

    async def test_failed_inspect_is_not_treated_as_a_reply(self):
        town = make_town()
        failed = mock.AsyncMock(return_value={"error": "connection refused"})
        send = mock.AsyncMock()
        with (
            mock.patch.object(middleman, "send_to_server_and_wait_response", failed),
            mock.patch.object(middleman, "send_to_client", send),
        ):
            await town.event_twitch_message(chat_message("!inspect"))
        send.assert_not_awaited()
        town.send_chat_message.assert_not_awaited()

    async def test_inspect_is_left_to_ravenbot_without_the_middleman(self):
        town = make_town()
        town.manager.middleman_connected = False
        ask = mock.AsyncMock()
        with mock.patch.object(middleman, "send_to_server_and_wait_response", ask):
            await town.event_twitch_message(chat_message("!inspect"))
        ask.assert_not_awaited()

    async def test_welcome_is_skipped_without_a_town_boost(self):
        town = make_town()
        town.cooldowns = mock.Mock()
        town.cooldowns.scoped.return_value.is_rate_limited.return_value = False
        town.welcome_message = "Welcome {userName}, {townSkill}"
        town.get_town_boost = mock.AsyncMock(return_value=[])
        with mock.patch("asyncio.sleep", mock.AsyncMock()):
            await RFChannel.first_time_joiner(town, TownMessage.from_twitch(chat_message("!join"), "1"))
        town.send_chat_message.assert_not_awaited()

    async def test_dungeon_loading_message_survives_the_dungeon_ending(self):
        town = make_town()
        del town.monitor_ravenfall_command
        town.sub_event = RFChannelSubEvent.DUNGEON_PREPARE
        town.dungeon = None
        with (
            mock.patch.dict(ravenfallchannel.COMMAND_TIMEOUTS, {"join": 5}),
            mock.patch("asyncio.sleep", mock.AsyncMock()),
        ):
            await town.monitor_ravenfall_command(message=TownMessage.from_twitch(chat_message("!join"), "1"))

    async def test_command_during_dungeon_preparation_gets_a_loading_reply(self):
        town = make_town()
        del town.monitor_ravenfall_command
        town.monitor_ravenbot_response = mock.Mock()
        town.sub_event = RFChannelSubEvent.DUNGEON_PREPARE
        town.dungeon = {"enemies": 12}
        chat = SimpleNamespace(
            room_cache={"town": SimpleNamespace(name="town")},
            _get_message_bucket=lambda _room: SimpleNamespace(put=mock.AsyncMock()),
            send_raw_irc_message=mock.AsyncMock(),
        )
        message = ChatMessage(chat, {
            "parameters": "!join",
            "tags": {"id": "message-id", "tmi-sent-ts": "0"},
            "command": {"channel": "#town"},
            "source": {"nick": "viewer"},
        })
        with mock.patch("asyncio.sleep", mock.AsyncMock()):
            await town.event_twitch_message(message)
        sent = chat.send_raw_irc_message.await_args.args[0]
        self.assertTrue(sent.startswith("@reply-parent-msg-id=message-id PRIVMSG #town :(Loading)"))
        self.assertIn("(12/49)", sent)
        town.monitor_ravenbot_response.assert_not_called()


class Watchdog(AsyncTestCase):
    async def test_monitor_state_is_reset_after_an_error(self):
        town = make_town()
        town.ravenbot_waiter.wait_for_message.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            await town._monitor_ravenbot_response_task("join")
        self.assertFalse(town.is_monitoring)
        self.assertIsNone(town.current_monitor)

    async def test_no_reply_restarts_ravenbot(self):
        town = make_town()
        with mock.patch("asyncio.sleep", mock.AsyncMock()):
            await town._monitor_ravenbot_response_task("join")
        town.restart_ravenbot.assert_awaited_once()
        self.assertEqual(town.ravenbot_restart_attempts["count"], 1)

    async def test_commands_during_a_restart_are_not_monitored(self):
        town = make_town()
        async with town.channel_restart_lock:
            await town._monitor_ravenbot_response_task("join")
        town.ravenbot_waiter.wait_for_message.assert_not_awaited()

    async def test_restart_starting_mid_wait_is_not_a_failure(self):
        town = make_town()

        async def restart_starts(**_kwargs):
            await town.channel_restart_lock.acquire()

        town.ravenbot_waiter.wait_for_message.side_effect = restart_starts
        await town._monitor_ravenbot_response_task("join")
        town.restart_ravenbot.assert_not_awaited()
        self.assertEqual(town.ravenbot_restart_attempts["count"], 0)


class PostRestart(AsyncTestCase):
    async def run_post_restart(self, town):
        ok = mock.AsyncMock(return_value={"status": 200})
        with (
            mock.patch.object(ravenfallchannel, "send_multichat_command", ok),
            mock.patch("asyncio.sleep", fast_sleep),
        ):
            await town._ravenfall_post_restart()
        return ok

    async def test_game_being_unreachable_does_not_crash_it(self):
        town = make_town()
        town.manager.middleman_connected = False
        town.get_query = mock.AsyncMock(
            side_effect=[None, {"players": 1}, None, {"players": 2}, {"players": 2}]
        )
        ok = await self.run_post_restart(town)
        ok.assert_awaited_once()

    async def test_players_that_never_settle_do_not_hold_it_forever(self):
        town = make_town()
        town.manager.middleman_connected = False
        counts = iter(range(1, 100000))
        town.get_query = mock.AsyncMock(side_effect=lambda *_a, **_k: {"players": next(counts)})
        ok = await asyncio.wait_for(self.run_post_restart(town), 5)
        ok.assert_awaited_once()


class ScrollQueue(AsyncTestCase):
    def make_town(self, entry: QueuedScroll) -> RFChannel:
        town = make_town()
        town.update_events_routine_first_iteration = False
        town.restart_task = None
        town.event = ravenfallchannel.RFChannelEvent.NONE
        town.scroll_queue_failures = 0
        town.scroll_queue_hold_until = 0.0
        town.events_known = True
        town.events_answered_at = 0.0
        town.scroll_uses = deque()
        town.manager.twitches["1"] = mock.Mock(update_redemption_status=mock.AsyncMock())
        town.scroll_queue.append(entry)
        return town

    def counts(self, amount: int):
        return mock.AsyncMock(return_value={"status": 200, "data": scroll_data(raid=amount, dungeon=amount)})

    async def tick(self, town, counts):
        town.manager.helper_source = multichat_source()
        town.manager.helper_source.client.get_scroll_counts = counts
        await town.scroll_queue_routine._coro(town)

    async def test_out_of_stock_entry_is_removed_and_refunded(self):
        town = self.make_town(QueuedScroll(ScrollType.RAID, None, None, "5", 12))
        add_credits = mock.AsyncMock()
        with (
            mock.patch.object(ravenfallchannel.db_utils, "add_credits", add_credits),
            mock.patch.object(ravenfallchannel, "get_async_session", mock.MagicMock()),
        ):
            await self.tick(town, self.counts(0))
        self.assertEqual(len(town.scroll_queue), 0)
        self.assertEqual(add_credits.await_args.args[1:3], ("5", 12))
        town.save_scroll_queue.assert_awaited()
        self.assertIn("refunded", town.send_chat_message.await_args.args[0])

    async def use_scroll(self, town, on_second):
        """Runs one tick that sends a scroll; `on_second(n)` plays the game after the nth second."""
        send = mock.AsyncMock(return_value={"status": 200})
        seconds = 0

        async def sleep(_seconds):
            nonlocal seconds
            seconds += 1
            await real_sleep(0)
            on_second(seconds)

        with (
            mock.patch.object(ravenfallchannel, "send_multichat_command", send),
            mock.patch("asyncio.sleep", sleep),
        ):
            await self.tick(town, self.counts(5))
        return send, seconds

    async def test_nothing_is_sent_while_the_game_answers_no_queries(self):
        town = self.make_town(QueuedScroll(ScrollType.DUNGEON, None, None, "5", 20))
        town.events_known = False
        counts = self.counts(5)
        await self.tick(town, counts)
        counts.assert_not_awaited()
        self.assertEqual(len(town.scroll_queue), 1)

    async def test_a_dungeon_that_loads_slowly_gets_one_scroll(self):
        town = self.make_town(QueuedScroll(ScrollType.DUNGEON, None, None, "5", 20))
        town.scroll_queue.append(QueuedScroll(ScrollType.DUNGEON, None, None, "5", 20))

        def game(second):
            town.events_known = False  # loading the dungeon
            if second == 21:
                town.scroll_uses.append(time.time())

        send, seconds = await self.use_scroll(town, game)
        send.assert_awaited_once()
        self.assertEqual(seconds, 21)
        self.assertEqual(len(town.scroll_queue), 1)
        self.assertEqual(town.scroll_queue_failures, 0)
        # The queries don't show the dungeon yet, but the next scroll waits
        town.events_known = True
        counts = self.counts(5)
        await self.tick(town, counts)
        counts.assert_not_awaited()

    async def test_a_scroll_the_game_ignores_fails_once_it_answers(self):
        town = self.make_town(QueuedScroll(ScrollType.RAID, None, None, "5", 12))

        def game(_second):
            town.events_answered_at = time.monotonic()

        send, seconds = await self.use_scroll(town, game)
        send.assert_awaited_once()
        self.assertEqual(seconds, ravenfallchannel.SCROLL_USE_WAIT)
        self.assertEqual(town.scroll_queue_failures, 1)
        self.assertEqual(len(town.scroll_queue), 1)

    async def test_failed_stock_check_keeps_the_queue(self):
        town = self.make_town(QueuedScroll(ScrollType.RAID, None, None, "5", 12))
        await self.tick(town, mock.AsyncMock(return_value={"status": 500, "error": "down"}))
        self.assertEqual(len(town.scroll_queue), 1)

    async def test_user_refund_removes_only_their_scrolls(self):
        free = QueuedScroll(ScrollType.DUNGEON, None, None, None, 0)
        mine_in_use = QueuedScroll(ScrollType.RAID, None, None, "5", 12)
        other = QueuedScroll(ScrollType.RAID, None, None, "6", 12)
        mine_a = QueuedScroll(ScrollType.DUNGEON, None, None, "5", 20)
        mine_b = QueuedScroll(ScrollType.RAID, None, None, "5", 12)
        town = self.make_town(mine_in_use)
        town.scroll_queue.extend([free, other, mine_a, mine_b])
        town.scroll_in_use = mine_in_use
        add_credits = mock.AsyncMock()
        with (
            mock.patch.object(ravenfallchannel.db_utils, "add_credits", add_credits),
            mock.patch.object(ravenfallchannel, "get_async_session", mock.MagicMock()),
        ):
            removed = await town.refund_user_scrolls(5)
        self.assertEqual(len(removed), 2)
        self.assertTrue(removed[0] is mine_a and removed[1] is mine_b)
        self.assertEqual(list(town.scroll_queue), [mine_in_use, free, other])
        self.assertEqual(
            [c.args[1:3] for c in add_credits.await_args_list], [("5", 20), ("5", 12)]
        )
        town.save_scroll_queue.assert_awaited()

    async def test_user_refund_with_nothing_queued(self):
        town = self.make_town(QueuedScroll(ScrollType.RAID, None, None, "6", 12))
        self.assertEqual(await town.refund_user_scrolls("5"), [])
        self.assertEqual(len(town.scroll_queue), 1)
        town.save_scroll_queue.assert_not_awaited()


class GameQueries(AsyncTestCase):
    async def test_unreadable_reply_counts_as_a_failed_query(self):
        response = mock.MagicMock()
        response.__aenter__ = mock.AsyncMock(return_value=response)
        response.__aexit__ = mock.AsyncMock(return_value=False)
        response.json = mock.AsyncMock(side_effect=ValueError("not json"))
        session = mock.MagicMock()
        session.__aenter__ = mock.AsyncMock(return_value=session)
        session.__aexit__ = mock.AsyncMock(return_value=False)
        session.get.return_value = response
        town = make_town()
        town.query_client = QueryClient("http://game")
        with mock.patch.object(query, "get_session", return_value=session):
            self.assertIsNone(await town.get_query("select * from session"))


class CoinTracking(AsyncTestCase):
    async def test_coins_use_their_own_endpoint(self):
        response = mock.MagicMock(status=200)
        response.__aenter__ = mock.AsyncMock(return_value=response)
        response.__aexit__ = mock.AsyncMock(return_value=False)
        response.json = mock.AsyncMock(return_value={})
        session = mock.MagicMock()
        session.__aenter__ = mock.AsyncMock(return_value=session)
        session.__aexit__ = mock.AsyncMock(return_value=False)
        session.post.return_value = response
        set_env(self, MULTICHAT_COMMAND_SERVER_HOST="127.0.0.1", MULTICHAT_COMMAND_SERVER_PORT="7200")
        with mock.patch.object(multichat_command, "get_session", return_value=session):
            await multichat_command.track_coin_use("viewer", 100)
        self.assertTrue(session.post.call_args.args[0].endswith("/track_coin_use"))


class Credits(AsyncTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.folder.name) / 'test.db'}")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.folder.cleanup()

    async def test_sessions_loaded_together_keep_every_change(self):
        async with AsyncSession(self.engine) as session:
            await db_utils.add_credits(session, 5, 100, "start")
            await session.commit()

        first = AsyncSession(self.engine)
        second = AsyncSession(self.engine)
        try:
            first_row = await db_utils.get_user_credits_raw(first, 5)
            second_row = await db_utils.get_user_credits_raw(second, 5)
            self.assertEqual((first_row.credits, second_row.credits), (100, 100))
            await db_utils.add_credits(first, 5, -30, "first")
            await first.commit()
            await db_utils.add_credits(second, 5, -30, "second")
            await second.commit()
        finally:
            await first.close()
            await second.close()

        async with AsyncSession(self.engine) as session:
            self.assertEqual(await db_utils.get_user_credits(session, 5), 40)


if __name__ == "__main__":
    unittest.main()


def fake_db(rows=()):
    """A stand-in for get_async_session whose queries find `rows`."""
    result = mock.MagicMock()
    result.scalars.return_value.all.return_value = list(rows)
    session = mock.MagicMock()
    session.execute = mock.AsyncMock(return_value=result)
    session.__aenter__ = mock.AsyncMock(return_value=session)
    session.__aexit__ = mock.AsyncMock(return_value=False)
    return mock.Mock(return_value=session), session


ONE_PLAYER = {"id": "c1", "name": "solo", "training": "None", "island": "Home", "sailing": False}


class PlayerList(AsyncTestCase):
    async def players(self, reply):
        town = make_town()
        town.get_query = mock.AsyncMock(return_value=reply)
        return await town.get_players()

    async def test_one_player_comes_back_as_a_list(self):
        self.assertEqual(await self.players(ONE_PLAYER), [ONE_PLAYER])

    async def test_empty_town_is_an_empty_list(self):
        self.assertEqual(await self.players({}), [])
        self.assertEqual(await self.players([]), [])

    async def test_failed_or_garbled_query_is_none(self):
        self.assertIsNone(await self.players(None))
        self.assertIsNone(await self.players("bad query"))

    async def test_many_players_are_unchanged(self):
        both = [ONE_PLAYER, dict(ONE_PLAYER, id="c2")]
        self.assertEqual(await self.players(both), both)

    async def run_restorers(self, reply):
        town = make_town()
        town.channel_name = "town"
        town.get_query = mock.AsyncMock(return_value=reply)
        factory, _session = fake_db()
        with mock.patch.object(ravenfallchannel, "get_async_session", factory):
            await town.fetch_auto_raids()
            await town.restore_auto_raids()
            await town.restore_sailors()

    async def test_one_player_town_does_not_crash_the_restorers(self):
        await self.run_restorers(ONE_PLAYER)

    async def test_failed_query_does_not_crash_the_restorers(self):
        await self.run_restorers(None)

    async def test_pre_restart_in_a_one_player_town_sends_randleave(self):
        town = make_town()
        town.get_query = mock.AsyncMock(return_value=ONE_PLAYER)
        town.multichat = mock.AsyncMock()
        factory, _session = fake_db()
        with mock.patch.object(ravenfallchannel, "get_async_session", factory):
            await town._ravenfall_pre_restart()
        town.multichat.assert_awaited_once_with("?randleave")


class BoxPids(AsyncTestCase):
    async def test_empty_listpids_output_means_no_pids(self):
        manager = Manager().make_manager(SimpleNamespace(channel_name="town", sandboxie_box="box"))
        for output in (None, ""):
            with mock.patch("bot.ravenfallmanager.runshell", mock.AsyncMock(return_value=(0, output))):
                self.assertEqual(await manager.list_box_pids(), {"town": []})

    async def test_pids_are_split_by_line(self):
        manager = Manager().make_manager(SimpleNamespace(channel_name="town", sandboxie_box="box"))
        with mock.patch("bot.ravenfallmanager.runshell", mock.AsyncMock(return_value=(0, "12\n34\n"))):
            self.assertEqual(await manager.list_box_pids(), {"town": ["12", "34"]})


class ShowCommand(AsyncTestCase):
    NOT_PLAYING = "You are not currently playing. Use !join to start playing!"

    async def run_character(self, invoked_with: str, target: str | None, player=None, **flags):
        town = make_town()
        town.get_player = mock.AsyncMock(return_value=player)
        town.get_sender_data = mock.AsyncMock(side_effect=lambda name: {"PlatformId": None, "Username": name})
        ctx = SimpleNamespace(
            invoked_with=invoked_with,
            message=SimpleNamespace(author_login="viewer", reply=mock.AsyncMock()),
        )
        cog = SimpleNamespace(_character_status=mock.AsyncMock())
        with mock.patch.object(middleman, "send_to_server", mock.AsyncMock()) as to_server:
            await info.InfoCog.character(cog, ctx, target, channel=town, **flags)
        self.status = cog._character_status
        return ctx.message.reply, to_server

    async def test_show_posts_the_status_of_a_present_player(self):
        await self.run_character("show", "someone", player={"name": "someone"})
        self.status.assert_awaited_once()

    async def test_silent_show_moves_the_camera_without_a_status(self):
        _, to_server = await self.run_character("show", "someone", player={"name": "someone"}, silent=True)
        to_server.assert_awaited_once()
        self.status.assert_not_awaited()

    def game_reply(self, correlation_id: str) -> dict:
        return {
            "Identifier": "message",
            "Format": self.NOT_PLAYING,
            "Args": [],
            "CorrelationId": correlation_id,
            "Recipent": {"Platform": "system", "PlatformUserName": ""},
        }

    def show_town(self) -> RFChannel:
        town = make_town()
        town.named_observes = deque(maxlen=50)
        town.rfloc = shared_localization()
        town.auto_end_ravebridge = False
        town.ravenfall_loc_strings_path = None
        town.get_sender_data = mock.AsyncMock(return_value={"PlatformId": None, "Username": "absent"})
        return town

    async def test_show_moves_the_camera_for_anyone(self):
        _, to_server = await self.run_character("Show", "someone")
        to_server.assert_awaited_once()
        sent = json.loads(to_server.await_args.args[1])
        self.assertEqual(sent["Identifier"], "observe")
        self.assertEqual(sent["Sender"]["Username"], "someone")

    async def test_show_without_a_target_is_left_to_ravenbot(self):
        _, to_server = await self.run_character("show", None)
        to_server.assert_not_awaited()

    async def test_character_does_not_move_the_camera(self):
        _, to_server = await self.run_character("char", "someone")
        to_server.assert_not_awaited()

    async def test_absent_target_gets_no_reply(self):
        reply, _ = await self.run_character("show", "someone")
        reply.assert_not_awaited()

    async def test_game_reply_to_a_named_observe_is_blocked(self):
        town = self.show_town()
        observe = {
            "Identifier": "observe",
            "CorrelationId": "abc",
            "Sender": {"PlatformId": "", "Username": "absent"},
        }
        await town.process_ravenbot_message(observe, None)
        self.assertEqual(await town.process_ravenfall_message(self.game_reply("abc"), None), {"block": True})

    async def test_game_reply_to_someone_else_is_kept(self):
        town = self.show_town()
        message = self.game_reply("other")
        self.assertIs(await town.process_ravenfall_message(message, None), message)


class TowerRushPassesThrough(AsyncTestCase):
    """`!tower rush` from any floor reaches the game (a pending freeze restart aside, see test_freeze_watch.py)."""

    def town(self) -> RFChannel:
        town = make_town()
        town.record_user = mock.AsyncMock()
        town.record_sender_data = mock.AsyncMock()
        town.tower = {"step": 25, "allcleared": False}
        return town

    def ravenbot(self, arguments: str) -> dict:
        sender = {"PlatformId": "7", "Username": "viewer", "DisplayName": "viewer", "Color": None}
        return {
            "Identifier": "tower_command", "CorrelationId": "msg1", "Sender": sender,
            "Content": json.dumps(arguments),
        }

    async def test_rushes_go_through(self):
        town = self.town()
        town.tower = {"step": 15, "allcleared": False}
        for arguments in ("rush", "rush 1", "rush 1-1 3-10", "rush all", "rush 3 1", "rush 2"):
            with self.subTest(arguments=arguments):
                message = self.ravenbot(arguments)
                self.assertIs(await town.process_ravenbot_message(message, None), message)
        town.send_chat_message.assert_not_awaited()

    async def test_other_tower_commands_go_through(self):
        town = self.town()
        message = self.ravenbot("part 1")
        self.assertIs(await town.process_ravenbot_message(message, None), message)


class ScaleCommands(AsyncTestCase):
    """!big/!small name a player for anyone, not only moderators; ?big/?small do it from the bot."""

    def town(self) -> RFChannel:
        town = make_town()
        town.scale_commands = {}
        town.named_observes = deque(maxlen=50)
        town.record_user = mock.AsyncMock()
        town.record_sender_data = mock.AsyncMock()

        async def sender_data(name):
            return {"PlatformId": "42", "Username": name, "IsModerator": False, "IsBroadcaster": False}
        town.get_sender_data = mock.AsyncMock(side_effect=sender_data)
        return town

    def ravenbot(self, correlation_id="msg1", **flags) -> dict:
        sender = {"PlatformId": "7", "Username": "viewer", "DisplayName": "viewer", "Color": None}
        sender.update(flags)
        return {"Identifier": "set_player_scale", "CorrelationId": correlation_id, "Sender": sender, "Content": "3.0"}

    async def test_named_player_is_scaled_for_a_viewer(self):
        town = self.town()
        town.record_scale_command("msg1", "@Someone")
        out = await town.process_ravenbot_message(self.ravenbot(), None)
        self.assertEqual(out["Sender"]["Username"], "someone")
        self.assertEqual(town.scale_commands, {})
        self.assertIn("msg1", town.named_observes)

    async def test_not_playing_reply_to_a_named_scale_is_blocked(self):
        town = self.town()
        town.rfloc = shared_localization()
        town.auto_end_ravebridge = False
        town.ravenfall_loc_strings_path = None
        town.record_scale_command("msg1", "absent")
        await town.process_ravenbot_message(self.ravenbot(), None)
        reply = ShowCommand.game_reply(ShowCommand, "msg1")
        self.assertEqual(await town.process_ravenfall_message(reply, None), {"block": True})

    async def test_bare_command_keeps_the_not_playing_reply(self):
        town = self.town()
        town.record_scale_command("msg1", None)
        await town.process_ravenbot_message(self.ravenbot(), None)
        self.assertNotIn("msg1", town.named_observes)

    async def test_chat_arriving_after_ravenbot_still_counts(self):
        town = self.town()
        task = asyncio.create_task(town.process_ravenbot_message(self.ravenbot(), None))
        await real_sleep(0.1)
        town.record_scale_command("msg1", "someone")
        out = await task
        self.assertEqual(out["Sender"]["Username"], "someone")

    async def test_bare_command_scales_the_viewer(self):
        town = self.town()
        town.record_scale_command("msg1", None)
        out = await town.process_ravenbot_message(self.ravenbot(), None)
        self.assertEqual(out["Sender"]["Username"], "viewer")
        town.get_sender_data.assert_not_awaited()

    async def test_moderators_are_left_to_ravenbot(self):
        town = self.town()
        town.record_scale_command("msg1", "someone")
        out = await town.process_ravenbot_message(self.ravenbot(IsModerator=True), None)
        self.assertEqual(out["Sender"]["Username"], "viewer")

    async def test_no_chat_message_leaves_it_alone(self):
        town = self.town()
        with mock.patch.object(ravenfallchannel, "SCALE_CHAT_WAIT", 0.05):
            out = await town.process_ravenbot_message(self.ravenbot(), None)
        self.assertEqual(out["Sender"]["Username"], "viewer")

    async def test_chat_records_big_and_small(self):
        town = self.town()
        town.twitch_message_waiter = SimpleNamespace(process_message=mock.AsyncMock())
        town.ravenbot_fallback = None
        town.monitoring_paused = True
        for text, msg_id in (("!big someone", "a"), ("!SMALL", "b"), ("!join", "c")):
            message = SimpleNamespace(text=text, id=msg_id, first=False, user=SimpleNamespace(id="9", name="viewer"))
            await town.event_twitch_message(message)
        self.assertEqual({k: v[1] for k, v in town.scale_commands.items()}, {"a": "someone", "b": None})

    async def run_scale(self, command: str, target: str | None, player=None):
        town = self.town()
        town.get_player = mock.AsyncMock(return_value=player)
        ctx = SimpleNamespace(message=SimpleNamespace(author_login="viewer", reply=mock.AsyncMock()))
        cog = info.InfoCog.__new__(info.InfoCog)
        with mock.patch.object(middleman, "send_to_server", mock.AsyncMock()) as to_server:
            await getattr(info.InfoCog, command)(cog, ctx, target, channel=town)
        return ctx.message.reply, to_server

    async def test_question_big_scales_a_named_player(self):
        _, to_server = await self.run_scale("big", "Someone", player={"name": "someone"})
        sent = json.loads(to_server.await_args.args[1])
        self.assertEqual(sent["Identifier"], "set_player_scale")
        self.assertEqual(sent["Sender"]["Username"], "someone")
        self.assertEqual(json.loads(sent["Content"]), 3.0)

    async def test_question_small_defaults_to_the_caller(self):
        _, to_server = await self.run_scale("small", None, player={"name": "viewer"})
        sent = json.loads(to_server.await_args.args[1])
        self.assertEqual(sent["Sender"]["Username"], "viewer")
        self.assertEqual(json.loads(sent["Content"]), 0.25)

    async def test_question_big_for_an_absent_player_replies(self):
        reply, to_server = await self.run_scale("big", "someone")
        to_server.assert_not_awaited()
        reply.assert_awaited_once()


class ShowForAnyone(AsyncTestCase):
    """!show <name> points the camera for any chatter; RavenBot only does it for moderators."""

    def town(self) -> RFChannel:
        town = make_town()
        town.named_observes = deque(maxlen=50)
        town.scale_commands = {}
        town.twitch_message_waiter = SimpleNamespace(process_message=mock.AsyncMock())
        town.ravenbot_fallback = None
        town.monitoring_paused = True
        town.get_sender_data = mock.AsyncMock(side_effect=lambda name: {"PlatformId": "42", "Username": name})
        return town

    async def chat(self, text: str, **user):
        town = self.town()
        fields = dict(id="9", name="viewer", mod=False, vip=False, badges={})
        fields.update(user)
        message = SimpleNamespace(text=text, id="msg1", first=False, user=SimpleNamespace(**fields))
        with mock.patch.object(middleman, "send_to_server", mock.AsyncMock()) as to_server:
            await town.event_twitch_message(message)
        return town, to_server

    async def test_viewer_shows_a_player(self):
        town, to_server = await self.chat("!show @Someone")
        sent = json.loads(to_server.await_args.args[1])
        self.assertEqual(sent["Identifier"], "observe")
        self.assertEqual(sent["CorrelationId"], "msg1")
        self.assertEqual(sent["Sender"]["Username"], "someone")
        self.assertIn("msg1", town.named_observes)

    async def test_viewer_shows_an_island(self):
        _, to_server = await self.chat("!show kyo")
        self.assertEqual(json.loads(to_server.await_args.args[1])["Sender"]["Username"], "kyo")

    async def test_bare_show_is_left_to_ravenbot(self):
        _, to_server = await self.chat("!show")
        to_server.assert_not_awaited()

    async def test_invisible_characters_are_not_a_target(self):
        _, to_server = await self.chat("!show ͏")
        to_server.assert_not_awaited()
        _, to_server = await self.chat("!show someone 󠀀")
        self.assertEqual(json.loads(to_server.await_args.args[1])["Sender"]["Username"], "someone")
        _, to_server = await self.chat("!show some͏one")
        self.assertEqual(json.loads(to_server.await_args.args[1])["Sender"]["Username"], "someone")

    async def test_moderators_and_broadcaster_are_left_to_ravenbot(self):
        for user in ({"mod": True}, {"badges": {"broadcaster": "1"}}, {"id": "1"}):
            _, to_server = await self.chat("!show someone", **user)
            to_server.assert_not_awaited()

    async def test_vip_island_is_left_to_ravenbot_but_not_a_player(self):
        _, to_server = await self.chat("!show kyo", vip=True)
        to_server.assert_not_awaited()
        _, to_server = await self.chat("!show someone", vip=True)
        to_server.assert_awaited_once()


class TowerScrollCommand(AsyncTestCase):
    """!ts: checks the shared stock, sends ?ts through multichat, reports the game's answer."""

    READ = "{player} reads a Tower Boss Scroll: every tower boss the stream has beaten is back ({count} called back)! Go to a boss's part (!tower 1-10) and !tower boss to fight it."
    BACK = "Every tower boss your stream has beaten is back already: go to its part and !tower boss to fight it. Your scroll is kept."

    def setUp(self):
        from bot.cogs import game
        from bot.messagewaiter import RavenfallMessageWaiter
        self.game = game
        self.town = make_town()
        self.town.rfloc = shared_localization()
        self.town.ravenfall_waiter = RavenfallMessageWaiter()
        self.town.is_restarting = lambda: False
        self.town.get_seconds_until_restart = lambda: 3600
        self.reply = mock.AsyncMock()
        self.ctx = SimpleNamespace(message=SimpleNamespace(reply=self.reply))

    async def run_ts(self, channel: dict, answer: dict | None = None):
        async def send(*_args):
            if answer is not None:
                await self.town.ravenfall_waiter.process_message(answer)
        sender = mock.AsyncMock(side_effect=send)
        self.town.manager.helper_source = multichat_source(scrolls={"channel": channel, "total": channel})
        with mock.patch.object(self.game, "send_multichat_command", sender), \
                mock.patch.object(self.game, "wait_for_message", self.short_wait):
            await self.game.GameCog.ts(SimpleNamespace(), self.ctx, channel=self.town)
        return sender

    async def short_wait(self, channel, check, timeout=15):
        from bot import gameio
        return await gameio.wait_for_message(channel, check, timeout=0.2)

    def message(self, fmt: str, *args) -> dict:
        return {"Identifier": "message", "Format": fmt, "Args": list(args), "CorrelationId": None}

    async def test_out_of_stock_is_refused(self):
        from bot.commands.exceptions import CommandError
        for channel in ({}, {"Tower Boss Scroll": 0}):
            with self.assertRaises(CommandError):
                await self.run_ts(channel)

    async def test_refused_during_a_restart(self):
        from bot.commands.exceptions import CommandError
        self.town.get_seconds_until_restart = lambda: 30
        with self.assertRaises(CommandError):
            await self.run_ts({"Tower Boss Scroll": 2})
        self.town.get_seconds_until_restart = lambda: 3600
        self.town.is_restarting = lambda: True
        with self.assertRaises(CommandError):
            await self.run_ts({"Tower Boss Scroll": 2})

    async def test_read_stays_quiet(self):
        # the game's announcement already says the bosses are back
        sender = await self.run_ts({"Tower Boss Scroll": 2}, self.message(self.READ, "helper", 3))
        self.assertEqual(sender.await_args.args[:3], ("?ts", "0", ""))
        self.reply.assert_not_awaited()

    async def test_kept_scroll_is_reported(self):
        await self.run_ts({"Tower Boss Scroll": 1}, self.message(self.BACK))
        self.reply.assert_awaited_once_with(self.game.TOWER_SCROLL_REPLIES["tower_scroll_back"])

    async def test_no_answer_stays_quiet(self):
        sender = await self.run_ts({"Tower Boss Scroll": 1}, self.message("Something else entirely."))
        sender.assert_awaited_once()
        self.reply.assert_not_awaited()
