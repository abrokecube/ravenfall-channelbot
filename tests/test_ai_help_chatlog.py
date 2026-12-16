"""Run with: python -m unittest tests.test_ai_help_chatlog

The local 24-hour chat log, the public mirror parser/failover, and the
channel-scoped `chat_log` tool.
"""

from __future__ import annotations

import asyncio
import time
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from unittest import mock

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot.ai_help import chatlog
from bot.ai_help.chatlog import (
    ChatLogBuffer,
    ChatLogEntry,
    ChatLogReader,
    ChatLogStore,
    ChatLogUnavailable,
    ChatMirror,
    make_chat_log_tool,
    normalize_timestamp,
    parse_log_lines,
)
from bot.ai_help.client import ToolError
from bot.ai_help.orchestrator import AskResult, Orchestrator
from bot.ai_help.service import AiHelpService
from bot.ai_help.sync import SourceSyncer
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import AskContext
from bot.config import Settings
from bot.commands.global_context import GlobalContext
from database.models import Base
from tests.async_case import AsyncTestCase

SAMPLE = (
    "[2026-12-03 10:00:00] #town1 alice: hello\r\n"
    "[2026-12-03 10:00:01] #town1 cubedravenbot: Player joined the raid\r\n"
    "[2026-12-03 10:00:02] #town1 bob: with: a colon\r\n"
    "[2026-12-03 10:00:03] #other carol: wrong channel\r\n"
    "not a log line\r\n"
)


def at(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp()


class BufferTests(AsyncTestCase):
    def test_drain_and_requeue(self):
        buffer = ChatLogBuffer(max_entries=2)
        for i in range(3):
            buffer.append(ChatLogEntry("100", "town1", "alice", f"line {i}", 1000 + i))
        self.assertEqual(len(buffer), 2)
        batch = buffer.drain(10)
        self.assertEqual([e.text for e in batch], ["line 1", "line 2"])
        buffer.requeue(batch)
        self.assertEqual([e.text for e in buffer.drain(10)], ["line 1", "line 2"])


class ParserTests(unittest.TestCase):
    def test_normalizes_seconds_and_milliseconds(self):
        self.assertEqual(normalize_timestamp(1796342437), 1796342437.0)
        self.assertEqual(normalize_timestamp(1796342437000), 1796342437.0)
        self.assertEqual(normalize_timestamp(1796342437000000), 1796342437.0)
        self.assertEqual(normalize_timestamp(None, default=1.5), 1.5)
        self.assertEqual(normalize_timestamp(float("nan"), default=1.5), 1.5)
        self.assertEqual(normalize_timestamp(0, default=1.5), 1.5)
        self.assertEqual(normalize_timestamp(10**30, default=1.5), 1.5)

    def test_parses_valid_lines_and_drops_the_rest(self):
        entries = parse_log_lines(SAMPLE, "town1")
        self.assertEqual([e.author for e in entries], ["alice", "cubedravenbot", "bob"])
        self.assertEqual(entries[2].text, "with: a colon")
        self.assertEqual(entries[0].timestamp, at(2026, 12, 3, 10, 0))
        self.assertEqual(entries[0].channel_name, "town1")

    def test_channel_is_case_insensitive(self):
        self.assertEqual(len(parse_log_lines(SAMPLE, "TOWN1")), 3)
        self.assertEqual(parse_log_lines(SAMPLE, "elsewhere"), [])


class StoreTests(AsyncTestCase):
    async def asyncSetUp(self):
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

        self.store = ChatLogStore(session_factory)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_add_dedupes_message_ids_and_queries(self):
        now = at(2026, 12, 4, 12)
        first = ChatLogEntry("100", "town1", "alice", "hello", now - 20, message_id="m1")
        second = ChatLogEntry("100", "town1", "bob", "!join", now - 10, message_id="m2")
        self.assertEqual(await self.store.add_many([first, second]), 2)
        self.assertEqual(await self.store.add_many([
            ChatLogEntry("100", "town1", "alice", "hello", now - 20, message_id="m1"),
            ChatLogEntry("100", "town1", "carol", "later", now - 5, message_id="m3"),
        ]), 1)
        rows = await self.store.query("100", now - 60, now)
        self.assertEqual([e.text for e in rows], ["hello", "!join", "later"])
        self.assertEqual([e.author for e in await self.store.query("100", now - 60, now, author="BOB")], ["bob"])
        self.assertEqual([e.text for e in await self.store.query("100", now - 60, now, text="join")], ["!join"])
        self.assertAlmostEqual(await self.store.oldest("100") or 0, now - 20, places=3)
        self.assertIsNone(await self.store.oldest("999"))

    async def test_prunes_older_than_retention(self):
        now = at(2026, 12, 4, 12)
        await self.store.add_many([
            ChatLogEntry("100", "town1", "alice", "old", now - 7200, message_id="old"),
            ChatLogEntry("100", "town1", "alice", "new", now - 60, message_id="new"),
        ])
        self.assertEqual(await self.store.prune(1, now=now), 1)
        self.assertEqual([e.text for e in await self.store.query("100", now - 86400, now)], ["new"])


class MirrorTests(AsyncTestCase):
    async def test_falls_back_in_order_and_caches(self):
        calls: list[str] = []
        clock = [1000.0]

        async def fetcher(url, timeout, max_bytes):
            calls.append(url)
            if "twitchmetrics" in url:
                return 500, b""
            return 200, SAMPLE.encode()

        mirror = ChatMirror(
            ["https://logs.twitchmetrics.xyz", "https://logs.zonian.dev"],
            fetcher=fetcher, clock=lambda: clock[0],
        )
        entries, source, errors = await mirror.fetch_day("town1", date(2026, 12, 3))
        self.assertEqual(source, "logs.zonian.dev")
        self.assertEqual(len(entries), 3)
        self.assertEqual(errors, [])
        self.assertIn("/channel/town1/2026/12/3", calls[0])
        before = len(calls)
        again, source, errors = await mirror.fetch_day("town1", date(2026, 12, 3))
        self.assertEqual(len(calls), before, "the second read is cached")
        self.assertEqual(source, "logs.zonian.dev")
        self.assertEqual(len(again), 3)
        self.assertEqual(errors, [])

    async def test_all_sources_failing(self):
        async def fetcher(url, timeout, max_bytes):
            return 503, b""

        mirror = ChatMirror(["https://a.example", "https://b.example"], fetcher=fetcher)
        entries, source, errors = await mirror.fetch_day("town1", date(2026, 12, 3))
        self.assertEqual(entries, [])
        self.assertIsNone(source)
        self.assertEqual(len(errors), 2)


class ReaderTests(AsyncTestCase):
    async def asyncSetUp(self):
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

        self.store = ChatLogStore(session_factory)
        self.now = at(2026, 12, 4, 12)
        self.fetched: list[str] = []

        async def fetcher(url, timeout, max_bytes):
            self.fetched.append(url)
            return 200, SAMPLE.encode()

        self.mirror = ChatMirror(
            ["https://logs.zonian.dev"], fetcher=fetcher, clock=lambda: 1000.0,
        )
        self.reader = ChatLogReader(
            self.store, self.mirror, retention_hours=24, max_days=3,
            max_lines=10, max_chars=2000, clock=lambda: self.now,
        )

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_local_window_and_filters(self):
        await self.store.add_many([
            ChatLogEntry("100", "town1", "alice", "hello there", self.now - 120, message_id="m1"),
            ChatLogEntry("100", "town1", "bob", "!join", self.now - 60, message_id="m2"),
            ChatLogEntry("999", "other", "carol", "not this town", self.now - 60, message_id="m3"),
        ])
        result = await self.reader.read("100", "town1", since=None, until=None, limit=10)
        self.assertEqual(result["channel"], "town1")
        self.assertEqual(result["sources"], ["local"])
        self.assertEqual(len(result["lines"]), 2)
        self.assertIn("alice: hello there", result["lines"][0])
        self.assertIn("bob: !join", result["lines"][1])
        filtered = await self.reader.read("100", "town1", user="ALICE", limit=10)
        self.assertEqual(len(filtered["lines"]), 1)
        searched = await self.reader.read("100", "town1", query="JOIN", limit=10)
        self.assertEqual(len(searched["lines"]), 1)

    async def test_reads_an_older_day_from_the_mirror(self):
        result = await self.reader.read("100", "town1", date_value="2026-12-03", limit=10)
        self.assertEqual(result["sources"], ["logs.zonian.dev"])
        self.assertEqual(len(result["lines"]), 3)
        self.assertTrue(all("2026-12-03" in line for line in result["lines"]))
        self.assertEqual(self.fetched, ["https://logs.zonian.dev/channel/town1/2026/12/3"])

    async def test_fills_a_gap_before_the_local_window(self):
        await self.store.add_many([
            ChatLogEntry("100", "town1", "alice", "recent", self.now - 60, message_id="m1"),
        ])
        result = await self.reader.read(
            "100", "town1",
            since=datetime(2026, 12, 3, 10, 0, tzinfo=UTC).isoformat(),
            until=datetime(2026, 12, 3, 10, 0, 5, tzinfo=UTC).isoformat(),
            limit=10,
        )
        self.assertEqual(result["sources"], ["logs.zonian.dev"])
        self.assertEqual(len(result["lines"]), 3)

    async def test_limits_and_reports_truncation(self):
        await self.store.add_many([
            ChatLogEntry("100", "town1", "alice", f"line {i}", self.now - 100 + i, message_id=f"m{i}")
            for i in range(10)
        ])
        result = await self.reader.read("100", "town1", limit=3)
        self.assertEqual(len(result["lines"]), 3)
        self.assertTrue(result["truncated"])
        self.assertIn("line 9", result["lines"][-1])

    async def test_unavailable_when_every_source_fails(self):
        async def failing(url, timeout, max_bytes):
            return 500, b""

        mirror = ChatMirror(["https://logs.zonian.dev"], fetcher=failing, clock=lambda: 1000.0)
        reader = ChatLogReader(self.store, mirror, clock=lambda: self.now)
        with self.assertRaises(ChatLogUnavailable):
            await reader.read(
                "100", "town1",
                since=datetime(2026, 12, 3, 10, 0, tzinfo=UTC).isoformat(),
                until=datetime(2026, 12, 3, 11, 0, tzinfo=UTC).isoformat(),
            )

    async def test_rejects_wide_ranges_and_bad_dates(self):
        with self.assertRaises(ValueError):
            await self.reader.read("100", "town1", date_value="not-a-date")
        with self.assertRaises(ValueError):
            await self.reader.read(
                "100", "town1",
                since=datetime(2026, 11, 1, tzinfo=UTC).isoformat(),
                until=datetime(2026, 12, 1, tzinfo=UTC).isoformat(),
            )
        with self.assertRaises(ValueError):
            await self.reader.read("100", "town1", date_value="2026-12-03", since="2026-12-03T00:00:00Z")

    async def test_reads_unflushed_buffer_entries_immediately_and_dedupes(self):
        buf = ChatLogBuffer()
        buf.append(ChatLogEntry("100", "town1", "bob", "just sent line", self.now - 1, message_id="b1"))
        buf.append(ChatLogEntry("200", "town2", "carol", "other channel line", self.now - 1, message_id="b2"))
        await self.store.add_many([
            ChatLogEntry("100", "town1", "alice", "older stored line", self.now - 30, message_id="s1"),
        ])
        reader = ChatLogReader(self.store, self.mirror, buffer=buf, clock=lambda: self.now)
        result = await reader.read("100", "town1", limit=10)
        self.assertEqual(result["sources"], ["local"])
        self.assertEqual(len(result["lines"]), 2)
        self.assertIn("alice: older stored line", result["lines"][0])
        self.assertIn("bob: just sent line", result["lines"][1])
        # Filtering by user/query also applies to buffered lines.
        filtered = await reader.read("100", "town1", user="bob", query="just sent", limit=10)
        self.assertEqual(len(filtered["lines"]), 1)
        self.assertIn("bob: just sent line", filtered["lines"][0])
        # If the same line is already in SQLite and still in the buffer, it appears once.
        await self.store.add_many([
            ChatLogEntry("100", "town1", "bob", "just sent line", self.now - 1, message_id="b1"),
        ])
        deduped = await reader.read("100", "town1", limit=10)
        self.assertEqual(len(deduped["lines"]), 2)


class ToolTests(AsyncTestCase):
    def setUp(self):
        self.reader = mock.Mock()
        self.ctx = AskContext("alice", "id-alice", "user", "town1", "100", True)

    async def test_tool_uses_the_invoking_channel(self):
        self.reader.read = mock.AsyncMock(return_value={"lines": []})
        tool = make_chat_log_tool(self.reader, self.ctx)
        await tool.handler(date="2026-12-03", limit=5)
        self.reader.read.assert_awaited_once_with(
            "100", "town1", since=None, until=None, date_value="2026-12-03",
            user=None, query=None, limit=5,
        )
        self.assertIn("channel", tool.parameters["properties"])

    async def test_tool_reads_another_own_channel(self):
        self.reader.read = mock.AsyncMock(return_value={"lines": []})
        own = mock.AsyncMock(return_value={"town2": "200", "Town1": "100"})
        tool = make_chat_log_tool(self.reader, self.ctx, own)
        await tool.handler(channel="#Town2", limit=5)
        self.reader.read.assert_awaited_once_with(
            "200", "town2", since=None, until=None, date_value=None,
            user=None, query=None, limit=5,
        )

    async def test_tool_resolves_a_channel_without_an_id_from_the_store(self):
        self.reader.read = mock.AsyncMock(return_value={"lines": []})
        self.reader.store.room_id_for = mock.AsyncMock(return_value="300")
        tool = make_chat_log_tool(self.reader, self.ctx, mock.AsyncMock(return_value={"town3": None}))
        await tool.handler(channel="town3")
        self.assertEqual(self.reader.read.await_args.args, ("300", "town3"))

    async def test_tool_refuses_other_channels(self):
        self.reader.read = mock.AsyncMock(return_value={"lines": []})
        tool = make_chat_log_tool(self.reader, self.ctx, mock.AsyncMock(return_value={"town2": "200"}))
        with self.assertRaises(ToolError) as caught:
            await tool.handler(channel="xqc")
        self.assertIn("#xqc isn't one of the bot's channels", str(caught.exception))
        self.assertIn("#town1, #town2", str(caught.exception))
        # Without a channel list only the invoking channel can be read.
        bare = make_chat_log_tool(self.reader, self.ctx)
        with self.assertRaises(ToolError):
            await bare.handler(channel="town2")
        self.reader.read.assert_not_awaited()

    async def test_unavailable_becomes_a_tool_error(self):
        self.reader.read = mock.AsyncMock(side_effect=ChatLogUnavailable("Older chat logs are unavailable right now."))
        tool = make_chat_log_tool(self.reader, self.ctx)
        with self.assertRaises(ToolError):
            await tool.handler(date="2026-12-03")


class OrchestratorToolTests(unittest.TestCase):
    def test_chat_log_is_offered_when_configured(self):
        orchestrator = Orchestrator(mock.Mock(), "small", mock.Mock(), chat_log=mock.Mock())
        ctx = AskContext("alice", "id-alice", "user", "town1", "100", True)
        tools = orchestrator.tools(ctx, "q", Transcript(None, "ask"), AskResult(reply=""))
        self.assertIn("chat_log", [tool.name for tool in tools])


class ServiceTests(AsyncTestCase):
    async def asyncSetUp(self):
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

        self.patch = mock.patch.object(chatlog, "get_async_session", session_factory)
        self.patch.start()
        settings = Settings(
            ai_help_enabled=True,
            ai_help_chat_log_enabled=True,
            ai_help_kb_dir="",
            ai_help_transcripts_dir="",
            bot_user_id="bot-id",
            ravenbot_user_id="raven-id",
        )
        self.service = AiHelpService(settings, GlobalContext(), client=None, syncer=SourceSyncer([]))
        self.store = ChatLogStore(session_factory)

    async def asyncTearDown(self):
        self.patch.stop()
        await self.engine.dispose()

    async def test_records_every_author_and_flushes(self):
        self.assertTrue(self.service.record_chat_message(
            "100", "town1", "ravenbot", "raven-id", "Player joined the raid", "m1",
        ))
        self.assertTrue(self.service.record_chat_message(
            "100", "town1", "alice", "alice-id", "!join", "m2",
        ))
        self.assertTrue(self.service.record_chat_message(
            "100", "town1", "alice", "alice-id", "!ask hi", "m3",
        ))
        await self.service._flush_chat_log()
        rows = await self.store.query("100", 0, at(2030, 1, 1))
        self.assertEqual([entry.text for entry in rows], ["Player joined the raid", "!join", "!ask hi"])
        self.assertEqual([entry.kind for entry in rows], ["ravenbot", "user", "user"])

    async def test_bot_reply_is_not_stored_twice(self):
        ctx = AskContext("alice", "alice-id", "user", "town1", "100", True)
        self.service.record_bot_reply(ctx, "Raids start every 30 minutes.")
        self.assertFalse(self.service.record_chat_message(
            "100", "town1", "bot", "bot-id", "Raids start every 30 minutes.", "echo-1",
        ))
        await self.service._flush_chat_log()
        rows = await self.store.query("100", 0, at(2030, 1, 1))
        self.assertEqual([entry.text for entry in rows], ["Raids start every 30 minutes."])
        self.assertEqual(rows[0].kind, "self")

    def test_own_lines_are_marked_as_the_bot(self):
        own = ChatLogEntry("100", "town1", "ownbot", "Swapped 3 items.", 0, kind="self")
        other = ChatLogEntry("100", "town1", "alice", "!exchange", 0)
        self.assertIn(" ownbot (you): Swapped 3 items.", ChatLogReader._format(own))
        self.assertIn(" alice: !exchange", ChatLogReader._format(other))

    async def test_twitch_millisecond_timestamps_are_normalized(self):
        expected = time.time() - 30
        self.service.record_chat_message(
            "100", "town1", "alice", "alice-id", "hello", "m-ms",
            timestamp=expected * 1000,
        )
        buffered = self.service.chat_log_buffer.snapshot()
        self.assertAlmostEqual(buffered[-1].timestamp, expected, places=3)
        await self.service._flush_chat_log()
        rows = await self.store.query("100", 0, at(2030, 1, 1))
        self.assertAlmostEqual(rows[0].timestamp, expected, places=3)

    async def test_service_chat_log_reads_unflushed_lines(self):
        self.assertTrue(self.service.record_chat_message(
            "100", "town1", "bob", "bob-id", "live chat line", "m-live",
        ))
        assert self.service.chat_log is not None
        result = await self.service.chat_log.read("100", "town1", limit=10)
        self.assertEqual(result["sources"], ["local"])
        self.assertTrue(any("bob: live chat line" in line for line in result["lines"]))
