"""Tests for the `!aisessions` / `!aisession` transcripts: parsing, conversations, descriptions, the paste and the commands."""

from __future__ import annotations

import dataclasses
import json
import re
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from async_case import AsyncTestCase

from bot.ai_help.chat_transcript import (
    DEFAULT_SINCE_S,
    MAX_LOOKBACK_S,
    SESSIONS_HINT,
    SINCE_ERROR,
    ChatTranscriptIndex,
    LiveJob,
    LiveRequester,
    LiveState,
    PasteCache,
    RunningItem,
    Scope,
    live_link,
    parse_session_file,
    running_line,
    sessions_hint,
    ToolCall,
    build_conversations,
    conversation_status,
    describe_run,
    find_by_time,
    parse_since,
    parse_when,
    queued_standalone,
    render_paste,
    render_single,
    research_estimate,
    select,
)
from bot.ai_help.orchestrator import AskResult, ChatUpdates
from bot.ai_help.sanitize import AI_MAX_MESSAGE, TWITCH_MAX_MESSAGE, utf16_len
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import AskContext, AskSession
from bot.cogs import ai_help as ai_help_cog
from bot.cogs.ai_help import AiHelpCog
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import TwitchMessageEvent
from bot.commands.global_context import GlobalContext
from bot.config import Settings
from bot.ai_help.service import AiHelpService
from ai_help_fakes import ScriptedClient
from bot.ai_help.memory import MemoryStore
from bot.ai_help.history_pages import HistoryStore
from database.models import Base
from tests.test_channel_bugfixes import set_env

T0 = datetime(2026, 12, 6, 14, 32, 5, tzinfo=UTC)
NOW = T0 + timedelta(hours=2)
CTX_FOR_HINTS = AskContext(
    caller_username="alice", caller_user_id="100", caller_role="user", channel_name="town1",
    channel_id="chan1", is_managed_town=True, message_id="msg-1",
)


def iso(dt: datetime) -> str:
    return dt.isoformat()


class TranscriptDir:
    """Writes transcript JSONL files the way `Transcript` lays them out."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def write(
        self, trigger: str, session_id: str, started: datetime, header: dict, events: list[dict],
        footer: dict | None = None,
    ) -> Path:
        day = self.root / started.strftime("%Y-%m-%d")
        day.mkdir(parents=True, exist_ok=True)
        path = day / f"{started.strftime('%H%M%S')}_{trigger}_{session_id}.jsonl"
        records = [{
            "kind": "header", "session_id": session_id, "trigger": trigger, "started_at": iso(started),
            "channel": "town1", "channel_id": "chan1", **header,
        }]
        records += events
        if footer is not None:
            records.append({"kind": "footer", **footer})
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return path


def tool_call(t: float, tool: str, arguments: dict, *, duration: float = 0.5, result: str = "ok", **extra) -> dict:
    return {
        "t": t, "kind": "tool_call", "agent": "orchestrator", "tool": tool, "arguments": arguments,
        "duration_s": duration, "result": result, **extra,
    }


def sent(t: float, text: str, started: datetime, **extra) -> dict:
    return {"t": t, "kind": "chat_sent", "text": text, "at": iso(started + timedelta(seconds=t)), **extra}


def write_thread(d: TranscriptDir) -> None:
    """alice's two-turn thread with a code check that answers after the first turn closed."""
    d.write(
        "ask", "ask1", T0,
        {"caller": "alice", "caller_user_id": "100", "question": "how does sailing exp work?",
         "thread_id": "ask1", "turn": 1},
        [
            sent(0.2, "[AI] Thinking...", T0),
            tool_call(2.0, "kb_search", {"query": "sailing exp"}),
            tool_call(2.5, "kb_read", {"path": "game/sailing.md", "title": "Sailing"}),
            tool_call(4.0, "send_chat_update", {"text": "Checking the code."}),
            sent(4.0, "[AI] Checking the sailing code, I'll ping you." + SESSIONS_HINT, T0),
            tool_call(
                6.0, "delegate_task", {"agent": "researcher", "title": "Sailing exp formula", "task": "x"},
                result='{"task_id": "t1", "status": "running"}',
            ),
            tool_call(7.0, "task_wait", {"task_id": "t1"}),
            # Written after the turn closed, when the code check finished.
            {"t": 97.0, "kind": "subagent_complete", "task_id": "t1", "agent": "researcher", "state": "completed"},
        ],
        {"finished_at": iso(T0 + timedelta(seconds=10)), "duration_s": 10.0, "outcome": "parked",
         "final_reply": None},
    )
    research_start = T0 + timedelta(seconds=6)
    d.write(
        "research", "res1", research_start,
        {"caller": "alice", "caller_user_id": "100", "question": "Sailing exp formula",
         "parent_session_id": "ask1", "queue_wait_s": 0.1},
        [sent(90.0, "[AI] @alice sailing exp is level x 25.", research_start, parent_session_id="ask1", to="alice")],
        {"finished_at": iso(research_start + timedelta(seconds=90)), "duration_s": 90.0, "final_reply": "x"},
    )
    turn2 = T0 + timedelta(minutes=5)
    d.write(
        "ask", "ask2", turn2,
        {"caller": "alice", "caller_user_id": "100", "question": "and for fishing?",
         "thread_id": "ask1", "turn": 2},
        [
            sent(0.1, "Thinking...", turn2),
            tool_call(1.0, "wiki_search", {"query": "fishing exp"}, error="boom"),
            sent(2.0, "Sending update...", turn2),
            tool_call(2.5, "delegate_task", {"agent": "data", "title": "Fishing levels", "task": "x"},
                      result='{"task_id": "t1", "status": "running"}'),
            {"t": 2.8, "kind": "subagent_complete", "task_id": "t1", "agent": "data", "state": "failed"},
            sent(3.0, "[AI] Fishing is level x 20. · Follow it with !aisessions", turn2),
        ],
        {"finished_at": iso(turn2 + timedelta(seconds=3)), "duration_s": 3.0, "final_reply": "Fishing is level x 20."},
    )


class ParseTests(unittest.TestCase):
    def test_parse_since(self) -> None:
        self.assertEqual(parse_since(None).seconds, DEFAULT_SINCE_S)
        self.assertEqual(DEFAULT_SINCE_S, 86400)
        self.assertEqual(parse_since("1d").seconds, 86400)
        self.assertEqual(parse_since("12h").seconds, 12 * 3600)
        self.assertEqual(parse_since("2").seconds, 2 * 86400, "a bare number is days")
        capped = parse_since("30d")
        self.assertEqual((capped.seconds, capped.clamped), (MAX_LOOKBACK_S, True))
        for bad in ("", "soon", "10s", True):
            self.assertEqual(parse_since(bad).error, SINCE_ERROR, bad)

    def test_parse_when(self) -> None:
        self.assertTrue(parse_when("last").last)
        q = parse_when("14:32")
        self.assertEqual((q.hour, q.minute, q.second, q.month), (14, 32, None, None))
        self.assertEqual(parse_when("14:32:05").second, 5)
        dated = parse_when("Dec 6 22:41")
        self.assertEqual((dated.month, dated.day, dated.hour), (12, 6, 22))
        self.assertEqual(parse_when("12-06 22:41").text(), "Dec 6 22:41")
        for bad in ("", "noon", "25:00", "Foo 6 10:00", "13-01 10:00"):
            self.assertIsNone(parse_when(bad), bad)


class ConversationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = TranscriptDir(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def index(self) -> ChatTranscriptIndex:
        return ChatTranscriptIndex(self.tmp.name, now=lambda: NOW.timestamp())

    def test_thread_merges_turns_routes_the_late_answer_and_describes_tools(self) -> None:
        write_thread(self.dir)
        convs = build_conversations(self.index().scan())
        self.assertEqual(len(convs), 1)
        conv = convs[0]
        self.assertEqual((conv.owner, conv.outcome, conv.start), ("alice", "answered", T0.timestamp()))
        lines = [(line.role, line.text) for line in conv.lines]
        self.assertEqual(lines, [
            ("question", "how does sailing exp work?"),
            ("tools", 'Searched notes for "sailing exp", read the note "Sailing"'),
            ("bot", "Checking the sailing code, I'll ping you."),
            ("tools", 'Started a code check: "Sailing exp formula", waited for it'),
            ("bot", "@alice sailing exp is level x 25."),
            ("tools", 'Finished the code check "Sailing exp formula"'),
            ("follow_up", "and for fishing?"),
            ("tools", 'Searched the wiki for "fishing exp" (failed), started a live-data lookup: "Fishing levels", '
                      'finished the live-data lookup "Fishing levels" (failed)'),
            ("bot", "Fishing is level x 20."),
        ])

    def test_legacy_transcript_rebuilds_lines_from_updates_and_the_footer(self) -> None:
        self.dir.write(
            "ask", "old1", T0,
            {"caller": "bob", "question": "what is a glorp?"},
            [
                {"t": 3.0, "kind": "preliminary_reply", "text": "Checking what a glorp is."},
                tool_call(2.0, "kb_search", {"query": "glorp"}),
            ],
            {"duration_s": 8.0, "final_reply": "No glorps here."},
        )
        conv = build_conversations(self.index().scan())[0]
        self.assertEqual(conv.outcome, "answered", "a footer without finished_at still finishes the turn")
        self.assertEqual([(line.role, line.text) for line in conv.lines], [
            ("question", "what is a glorp?"),
            ("tools", 'Searched notes for "glorp"'),
            ("bot", "Checking what a glorp is."),
            ("bot", "No glorps here."),
        ])
        self.assertEqual(conv.last - conv.start, 8.0)

    def test_standalone_audit_and_live_state(self) -> None:
        started = T0 + timedelta(minutes=30)
        self.dir.write(
            "audit", "aud1", started,
            {"caller": "mod1", "caller_user_id": "1", "question": "dungeon auto-join cost", "queue_wait_s": 4.0},
            [tool_call(5.0, "kb_read", {"path": "x"})],
        )
        live = LiveState(jobs=(LiveJob("aud1", "audit", "dungeon auto-join cost", 0, started.timestamp() - 4,
                                       started.timestamp()),))
        conv = build_conversations(self.index().scan(), live)[0]
        self.assertTrue(conv.running)
        self.assertEqual(conv.lines[0].text, "!aiaudit dungeon auto-join cost")
        self.assertEqual(conv.start, started.timestamp() - 4.0)
        now = started.timestamp() + 110
        self.assertEqual(
            conversation_status(conv, now, 120.0),
            "running 1m50s, audit running 1m50s (usually about 2 min)",
        )
        # Crashed: not live and no footer.
        self.assertEqual(build_conversations(self.index().scan())[0].outcome, "stopped")

    def test_queued_standalone_audit_shows_before_its_transcript_exists(self) -> None:
        req = LiveRequester("chan1", "town1", "1", "mod1", None)
        live = LiveState(jobs=(LiveJob("aud9", "audit", "fishing", 2, NOW.timestamp(), None, (req,)),))
        mine = queued_standalone(live, Scope(user_id="1", login="mod1"), [])
        self.assertEqual([j.session_id for j in mine], ["aud9"])
        self.assertEqual(queued_standalone(live, Scope(user_id="2", login="x"), []), [])

    def test_scope_since_and_search(self) -> None:
        write_thread(self.dir)
        self.dir.write("ask", "b1", T0 + timedelta(hours=1), {"caller": "bob", "caller_user_id": "200", "question": "hi"},
                       [sent(1.0, "hello", T0 + timedelta(hours=1))], {"duration_s": 1.0})
        self.dir.write("ask", "c1", T0, {"caller": "carol", "question": "elsewhere", "channel_id": "chan2",
                                         "channel": "town2"}, [], {"duration_s": 1.0})
        convs = build_conversations(self.index().scan())
        now = NOW.timestamp()
        everyone = select(convs, Scope(), since_s=MAX_LOOKBACK_S, now=now)
        self.assertEqual([c.owner for c in everyone], ["bob", "alice", "carol"], "newest first, every channel")
        alice = select(convs, Scope(user_id="100", login="alice"), since_s=MAX_LOOKBACK_S, now=now)
        self.assertEqual([c.owner for c in alice], ["alice"])
        recent = select(convs, Scope(), since_s=3600, now=now)
        self.assertEqual([c.owner for c in recent], ["bob"])
        found = select(convs, Scope(), since_s=MAX_LOOKBACK_S, now=now, search="LEVEL X 25")
        self.assertEqual([c.owner for c in found], ["alice"])

    def test_find_by_time(self) -> None:
        write_thread(self.dir)
        self.dir.write("ask", "b1", T0 + timedelta(seconds=20), {"caller": "bob", "question": "hi"}, [],
                       {"duration_s": 1.0})
        convs = build_conversations(self.index().scan())
        self.assertEqual(len(find_by_time(convs, parse_when("14:32"))), 2)
        self.assertEqual([c.owner for c in find_by_time(convs, parse_when("14:32:05"))], ["alice"])
        self.assertEqual([c.owner for c in find_by_time(convs, parse_when("last"))], ["bob"])
        self.assertEqual(find_by_time(convs, parse_when("Dec 5 14:32")), [])

    def test_research_estimate_is_the_median(self) -> None:
        for i, duration in enumerate((60.0, 120.0, 300.0)):
            self.dir.write("research", f"r{i}", T0 + timedelta(minutes=i), {"question": "q"}, [],
                           {"duration_s": duration})
        self.assertEqual(research_estimate(self.index().scan(), NOW.timestamp()), 120.0)


class DescribeTests(unittest.TestCase):
    def test_merging_counts_running_and_overflow(self) -> None:
        def call(tool: str, **args) -> ToolCall:
            return ToolCall(tool, args, 0.0)

        reads = [call("kb_read", path=f"game/note-{i}.md") for i in range(5)]
        self.assertEqual(
            describe_run(reads, {}, {}),
            'Read the notes "Note 0", "Note 1", "Note 2", … (5 times)',
        )
        self.assertEqual(describe_run([call("compute"), call("compute")], {}, {}), "Ran a calculation (2 times)")
        running = ToolCall("wiki_search", {"query": "boats"}, 0.0, running=True)
        self.assertEqual(describe_run([running], {}, {}), 'Searching the wiki for "boats"…')
        failed = [ToolCall("delegate_task", {"agent": "data"}, 0.0, failed=True)] * 2
        self.assertEqual(describe_run(failed, {}, {}), "Started a live-data lookup (2 times, failed)")
        self.assertEqual(
            describe_run([call("task_status", task_id="t1")], {"t1": "Sailing exp"}, {}),
            'Checked on "Sailing exp"',
        )
        self.assertEqual(
            describe_run([call("session_read", session_id="s1")], {}, {"s1": T0.timestamp()}),
            "Read the 14:32 conversation",
        )
        many = [call("kb_search", query=f"query number {i} " + "x" * 30) for i in range(3)]
        many += [call(tool) for tool in ("compute", "get_current_time", "leave_feedback", "chat_log")] * 1
        many += [call("wiki_search", query="y" * 60), call("memory_search", query="z" * 60),
                 call("session_list", query="w" * 60)]
        text = describe_run(many, {}, {})
        self.assertRegex(text, r" and \d+ more actions?$")
        self.assertLessEqual(len(text), 450)


class PasteTests(AsyncTestCase):
    def test_render_paste_groups_by_day_and_caps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = TranscriptDir(Path(tmp))
            write_thread(d)
            d.write("ask", "y1", T0 - timedelta(days=1), {"caller": "alice", "caller_user_id": "100",
                                                         "question": "yesterday *bold*"},
                    [sent(1.0, "see https://example.com/x.", T0 - timedelta(days=1))], {"duration_s": 1.0})
            convs = build_conversations(ChatTranscriptIndex(tmp, now=lambda: NOW.timestamp()).scan())
        title, md = render_paste(convs, since=parse_since("7d"), now=NOW.timestamp(),
                                 label="Your conversations")
        self.assertTrue(title.startswith("!ask conversations: last 7 days"))
        self.assertLess(md.index("## Sunday, Dec 6"), md.index("## Saturday, Dec 5"))
        self.assertIn("### 14:32 · alice · #town1 · 5m03s · answered", md)
        self.assertIn('- `14:32:10` ⚙ Started a code check: "Sailing exp formula", waited for it', md)
        self.assertIn("**alice** (follow-up): and for fishing?", md)
        self.assertIn("yesterday \\*bold\\*", md)
        self.assertIn("<https://example.com/x>.", md)
        self.assertNotIn("Follow it with", md)
        self.assertNotIn("Thinking...", md)
        self.assertIn(r"**bot:** \[AI\] Fishing is level x 20.", md)
        _title, capped = render_paste(convs, since=parse_since("7d"), now=NOW.timestamp(),
                                      label="x", char_cap=700)
        self.assertIn("1 older conversation omitted due to the size limit.", capped)
        self.assertNotIn("yesterday", capped)

    def test_conversation_across_channels_is_labelled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = TranscriptDir(Path(tmp))
            d.write("ask", "m1", T0, {"caller": "alice", "caller_user_id": "100", "question": "my level?",
                                      "thread_id": "m1", "turn": 1},
                    [sent(1.0, "[AI] You're level 50.", T0)],
                    {"duration_s": 1.0, "final_reply": "You're level 50."})
            turn2 = T0 + timedelta(minutes=2)
            d.write("ask", "m2", turn2, {"caller": "alice", "caller_user_id": "100", "question": "and here?",
                                         "thread_id": "m1", "turn": 2, "channel": "town2", "channel_id": "chan2"},
                    [{"t": 0.5, "kind": "steer", "text": "the dungeon one", "channel": "town2"},
                     sent(1.0, "[AI] Here you're 60.", turn2, channel="town2")],
                    {"duration_s": 1.0, "final_reply": "Here you're 60."})
            d.write("ask", "o1", T0 + timedelta(minutes=10), {"caller": "bob", "caller_user_id": "200",
                                                             "question": "hi"},
                    [sent(1.0, "[AI] hello", T0 + timedelta(minutes=10))], {"duration_s": 1.0})
            convs = build_conversations(ChatTranscriptIndex(tmp, now=lambda: NOW.timestamp()).scan())
        moved = next(c for c in convs if c.owner == "alice")
        self.assertEqual(moved.channels, ["town1", "town2"])
        self.assertTrue(moved.spans_channels)
        self.assertEqual(
            [(line.role, line.channel) for line in moved.lines],
            [("question", "town1"), ("bot", "town1"), ("follow_up", "town2"), ("follow_up", "town2"),
             ("bot", "town2")],
        )
        # Both channels' conversations show up wherever the history is read.
        self.assertEqual(select(convs, Scope(), since_s=MAX_LOOKBACK_S, now=NOW.timestamp()), convs)
        _title, md = render_paste(convs, since=parse_since("7d"), now=NOW.timestamp(), label="All conversations")
        self.assertIn("### 14:32 · alice · #town1, #town2 · ", md)
        self.assertIn("`14:32:06` \[#town1\] **bot:**", md)
        self.assertIn("`14:34:06` \[#town2\] **bot:**", md)
        self.assertIn("### 14:42 · bob · #town1 · ", md)
        self.assertNotIn("\[#town1\] **bob", md, "one-channel conversations aren't labelled")

    async def test_paste_cache_uploads_once(self) -> None:
        upload = mock.AsyncMock(side_effect=["https://bin/1", "https://bin/2"])
        cache = PasteCache(upload, size=1)
        self.assertEqual(await cache.url("t", "a"), "https://bin/1")
        self.assertEqual(await cache.url("t", "a"), "https://bin/1")
        self.assertEqual(await cache.url("t", "b"), "https://bin/2")
        self.assertEqual(upload.await_count, 2)


class HintTests(AsyncTestCase):
    async def test_hint_goes_on_the_first_update_while_a_code_check_runs(self) -> None:
        posted: list[str] = []

        async def send(text: str) -> None:
            posted.append(text)

        live = {"research": False}
        session = AskSession(CTX_FOR_HINTS, initial_question="q", reply_fn=send)
        updates = ChatUpdates(
            result=AskResult(reply=""), transcript=Transcript(None, "ask"), budget=AI_MAX_MESSAGE,
            reply_fn=lambda: send, research_live=lambda: live["research"], session=session,
        )
        await updates.post("Looking it up.", "opening")
        live["research"] = True
        await updates.post("x" * 1200, "park")
        await updates.post("Still checking.", "steer")
        self.assertEqual(posted[0], "[AI] Looking it up.", "no code check yet")
        self.assertTrue(posted[1].endswith(SESSIONS_HINT))
        self.assertEqual(utf16_len(posted[1]), TWITCH_MAX_MESSAGE, "the hint never pushes it past the limit")
        self.assertEqual(posted[2], "[AI] Still checking.", "only once per turn")
        self.assertTrue(session.research_hint_sent)


class CommandTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.logs = Path(self.tmp.name) / "logs"
        write_thread(TranscriptDir(self.logs))
        TranscriptDir(self.logs).write(
            "ask", "b1", T0 + timedelta(seconds=40), {"caller": "bob", "caller_user_id": "200", "question": "hi"},
            [sent(1.0, "[AI] hello bob", T0 + timedelta(seconds=40))], {"duration_s": 1.0},
        )
        settings = Settings(
            ai_help_enabled=True,
            opencode_api_key="test-key",
            ai_help_orchestrator_model="small",
            ai_help_kb_dir=str(Path(self.tmp.name) / "kb"),
            ai_help_transcripts_dir=str(self.logs),
            ai_help_wiki_enabled=False,
            ai_help_chat_log_enabled=False,
        )
        self.gctx = GlobalContext()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(self.engine, expire_on_commit=False)

        @asynccontextmanager
        async def session_factory():
            async with maker() as session:
                yield session
                await session.commit()

        self.service = AiHelpService(
            settings, self.gctx, client=ScriptedClient([]), memory=MemoryStore(session_factory=session_factory),
        )
        self.service.chat_transcripts._now = lambda: NOW.timestamp()
        self.event_manager = EventManager(self.gctx)
        self.event_manager.add_dispatcher(CommandDispatcher())
        await self.event_manager.add_cog(AiHelpCog, service=self.service)
        self.cog: AiHelpCog = self.event_manager.cogs["AiHelpCog"]
        self.cog._loaded = True  # no saved switches or bans
        self.cog._lookup_twitch_id = mock.AsyncMock(return_value="100")
        self.uploads: list[tuple[str, str]] = []

        async def upload(text: str, markdown: bool = False, title: str = "") -> str:
            self.uploads.append((title, text))
            return f"https://bin/{len(self.uploads)}"

        self.upload = mock.patch.object(ai_help_cog, "upload_to_bin", upload)
        self.upload.start()
        self.clock = mock.patch.object(ai_help_cog.time, "time", lambda: NOW.timestamp())
        self.clock.start()
        # Cooldowns live on the command functions, shared by every cog instance.
        self.no_cooldown = mock.patch("bot.commands.cooldown.Cooldown.get_retry_after", return_value=0)
        self.no_cooldown.start()

    async def asyncTearDown(self) -> None:
        self.no_cooldown.stop()
        self.clock.stop()
        self.upload.stop()
        await self.cog.stop()
        await self.engine.dispose()
        self.tmp.cleanup()

    async def dispatch(self, text: str, *, user: str = "alice", user_id: str = "100",
                       roles: set[UserRole] | None = None) -> list[str]:
        twitch_chat = mock.AsyncMock()
        event = TwitchMessageEvent(
            platform=EventSource.Twitch, data=mock.Mock(), text=text, id="msg-1",
            author_login=user, author_name=user, author_id=user_id,
            author_roles=roles if roles is not None else {UserRole.USER},
            room_name="town1", room_id="chan1", bot_user_login="bot", bot_user_name="bot",
            bot_user_id="bot-id", bot_twitch=mock.Mock(), channel_twitch=None, twitch_chat=twitch_chat,
        )
        await self.event_manager.process_event(event)
        return [c.args[1] for c in twitch_chat.send_message.call_args_list]

    async def test_aisessions_shows_only_the_callers_conversations(self) -> None:
        replies = await self.dispatch("!aisessions")
        self.assertEqual(replies, ["Your !ask conversations, last day (UTC): https://bin/1"])
        title, md = self.uploads[0]
        self.assertIn("Your conversations", md)
        self.assertIn("how does sailing exp work?", md)
        self.assertNotIn("hello bob", md)

    async def test_anyone_can_see_others(self) -> None:
        replies = await self.dispatch("!aisessions --all", user="bob", user_id="200")
        self.assertEqual(replies, ["All !ask conversations, last day (UTC): https://bin/1"])
        self.assertIn("how does sailing exp work?", self.uploads[0][1])
        replies = await self.dispatch("!aisessions @alice", user="bob", user_id="200")
        self.assertEqual(replies, ["alice's !ask conversations, last day (UTC): https://bin/2"])
        replies = await self.dispatch("!aisession 14:32:05 @alice", user="bob", user_id="200")
        self.assertTrue(replies[0].startswith("Dec 6 14:32 UTC · alice"), replies[0])

    async def test_mod_all_and_since(self) -> None:
        replies = await self.dispatch("!aisessions --all --since=30d", user="mod1", user_id="1",
                                      roles={UserRole.MODERATOR})
        self.assertEqual(replies, ["All !ask conversations, last 7 days (UTC, 7 days max): https://bin/1"])
        self.assertIn("hello bob", self.uploads[0][1])
        self.assertIn("how does sailing exp work?", self.uploads[0][1])
        replies = await self.dispatch("!aisessions --since=soon")
        self.assertEqual(replies, [SINCE_ERROR])
        replies = await self.dispatch("!aisessions --search=nothing-like-this", user="bob", user_id="200")
        self.assertEqual(replies, ["You have no !ask conversations matching that in the last day (UTC)."])

    async def test_running_conversation_goes_in_the_chat_line(self) -> None:
        now = NOW.timestamp()
        self.service.live_state = lambda: LiveState(
            ask_session_ids=frozenset({"ask2"}),
            jobs=(LiveJob("res1", "research", "Sailing exp formula", 0, now - 70, now - 50,
                          (LiveRequester("chan1", "town1", "100", "alice", "ask2"),)),),
        )
        replies = await self.dispatch("!aisessions")
        self.assertEqual(len(replies), 1)
        self.assertIn('Running now: 14:32 "how does sailing exp work?" running', replies[0].replace("󠀀", ""))
        self.assertIn("code check running 50s", replies[0].replace("󠀀", ""))
        self.assertTrue(replies[0].endswith("· your !ask conversations, last day (UTC): https://bin/1"))
        self.assertLessEqual(utf16_len(replies[0]), TWITCH_MAX_MESSAGE)

    async def test_aisession_by_time(self) -> None:
        replies = await self.dispatch("!aisession 14:32")
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].startswith("Dec 6 14:32 UTC · alice · 5m03s · answered: "), replies[0])
        self.assertIn("Fishing is level x 20.", replies[0].replace("\U000e0000", ""))
        self.assertTrue(replies[0].endswith(" · https://bin/1"))
        self.assertIn("!ask conversation: Dec 6 14:32 (UTC), alice", self.uploads[0][0])

        replies = await self.dispatch("!aisession 14:32 --all", user="mod1", user_id="1", roles={UserRole.MODERATOR})
        self.assertEqual(replies, ["2 conversations started at that time: 14:32:45 bob, 14:32:05 alice. Add the seconds or @user."])
        replies = await self.dispatch("!aisession 09:00")
        self.assertEqual(replies, ["You have no !ask conversation from 09:00 UTC in the last 7 days."])
        replies = await self.dispatch("!aisession whenever")
        self.assertIn("Provide a UTC start time", replies[0])

    async def test_aisession_defaults_to_the_last_one(self) -> None:
        last = await self.dispatch("!aisession last")
        self.assertEqual(await self.dispatch("!aisession"), last)


LIVE_THREAD = "a1b2c3d4e5f6"
QUEUED_AUDIT = "cccccccccccc"


class LiveLinkTests(AsyncTestCase):
    def test_hint_is_the_live_link_or_the_old_hint(self) -> None:
        set_env(self, SITE_PUBLIC_URL="")
        self.assertEqual(sessions_hint(LIVE_THREAD), SESSIONS_HINT)
        set_env(self, SITE_PUBLIC_URL="https://rf.example/")
        self.assertEqual(sessions_hint(LIVE_THREAD), " • Live: https://rf.example/s/a1b2c3d4e5f6")
        self.assertEqual(sessions_hint("ask1"), SESSIONS_HINT, "only real thread ids make links")
        self.assertIsNone(live_link("A1B2C3D4E5F6"))

    def test_sent_lines_lose_the_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = TranscriptDir(Path(tmp)).write(
                "ask", LIVE_THREAD, T0, {"caller": "alice", "question": "q", "thread_id": LIVE_THREAD},
                [sent(1.0, "[AI] Checking the code. • Live: https://rf.example/s/a1b2c3d4e5f6", T0),
                 sent(2.0, "[AI] Checking more. • Live: https://rf.other/s/a1b2c3d4e5f6", T0)],
            )
            parsed = parse_session_file(path)
        self.assertEqual([line.text for line, _ in parsed.sent], ["Checking the code.", "Checking more."])

    def test_running_line_never_cuts_a_link(self) -> None:
        link = "https://rf.example/s/a1b2c3d4e5f6"
        items = [
            RunningItem(f"14:3{i} ", "a fairly long question about sailing experience " * 2, "running 1m", link)
            for i in range(4)
        ]
        full = running_line(items, 1000)
        self.assertEqual(full.count(link), 4)
        self.assertIn("a fairly long question about sailing", full)
        # Shorter questions come first...
        tight = running_line(items, 250)
        self.assertEqual(tight.count(link), 4, tight)
        self.assertLessEqual(utf16_len(tight), 250)
        # ...then whole entries go.
        fewer = running_line(items, 130)
        self.assertIn("+", fewer)
        self.assertLessEqual(utf16_len(fewer), 130)
        for part in fewer.removeprefix("Running now: ").split(", "):
            if not part.startswith("+"):
                self.assertTrue(part.endswith(link), part)
        self.assertIsNone(running_line(items, 20))

    async def test_paste_links_every_conversation(self) -> None:
        set_env(self, SITE_PUBLIC_URL="https://rf.example")
        with tempfile.TemporaryDirectory() as tmp:
            d = TranscriptDir(Path(tmp))
            d.write("ask", LIVE_THREAD, NOW - timedelta(minutes=1),
                    {"caller": "alice", "question": "live one", "thread_id": LIVE_THREAD}, [])
            d.write("ask", "0a0b0c0d0e0f", NOW - timedelta(minutes=9),
                    {"caller": "alice", "question": "done one", "thread_id": "0a0b0c0d0e0f"}, [],
                    {"finished_at": iso(NOW - timedelta(minutes=8)), "duration_s": 60.0})
            files = ChatTranscriptIndex(tmp, now=lambda: NOW.timestamp()).scan()
        convs = build_conversations(files, LiveState(ask_session_ids=frozenset({LIVE_THREAD})))
        _title, md = render_paste(convs, since=parse_since(None), now=NOW.timestamp(),
                                  label="All")
        self.assertEqual(md.count("Live: <https://rf.example/s/"), 1)
        self.assertIn("Live: <https://rf.example/s/a1b2c3d4e5f6>", md)
        self.assertIn("Page: <https://rf.example/s/0a0b0c0d0e0f>", md, "finished ones link their page too")
        running = next(c for c in convs if c.running)
        self.assertNotIn("Live:", render_single(running, NOW.timestamp(), live_links=False)[1])


class LiveLinkCommandTests(AsyncTestCase):
    """`!aisessions` and `!aisession` with the site on."""

    async def asyncSetUp(self) -> None:
        await CommandTests.asyncSetUp(self)
        set_env(self, SITE_PUBLIC_URL="https://rf.example")
        self.service.history_pages = HistoryStore(Path(self.tmp.name) / "history", now=lambda: NOW.timestamp())
        self.service.settings = dataclasses.replace(self.service.settings, site_public_url="https://rf.example")
        started = NOW - timedelta(minutes=1)
        TranscriptDir(self.logs).write(
            "ask", LIVE_THREAD, started,
            {"caller": "alice", "caller_user_id": "100", "question": "how do pets level " * 6,
             "thread_id": LIVE_THREAD},
            [sent(1.0, "[AI] Checking the code. • Live: https://rf.example/s/a1b2c3d4e5f6", started)],
        )
        now = NOW.timestamp()
        req = LiveRequester("chan1", "town1", "100", "alice", None)
        self.service.live_state = lambda: LiveState(
            ask_session_ids=frozenset({LIVE_THREAD}),
            jobs=(LiveJob(QUEUED_AUDIT, "audit", "fishing audit", 1, now - 5, None, (req,)),),
        )

    asyncTearDown = CommandTests.asyncTearDown
    dispatch = CommandTests.dispatch

    async def test_aisessions_links_running_and_queued_and_its_page(self) -> None:
        replies = await self.dispatch("!aisessions")
        self.assertEqual(len(replies), 1)
        reply = replies[0]
        self.assertIn("https://rf.example/s/a1b2c3d4e5f6", reply)
        self.assertIn("https://rf.example/s/cccccccccccc", reply)
        self.assertIn("https://rf.example/h/", reply, "chat links have the scheme")
        self.assertLessEqual(utf16_len(reply), TWITCH_MAX_MESSAGE)
        self.assertEqual(self.uploads, [], "the site has the list, no paste")
        m = re.search(r"your !ask conversations, last day \(UTC\): https://rf\.example/h/([0-9a-f]{16})$", reply)
        self.assertIsNotNone(m, reply)
        query = self.service.history_pages.load(m.group(1))
        self.assertEqual((query.user_id, query.login, query.search), ("100", "alice", ""))
        self.assertAlmostEqual(query.start, NOW.timestamp() - DEFAULT_SINCE_S)
        again = await self.dispatch("!aisessions")
        self.assertTrue(again[0].endswith(m.group(0)), "the same filter gets the same link")

    async def test_aisession_links_the_conversations_page(self) -> None:
        replies = await self.dispatch("!aisession last")
        self.assertTrue(replies[0].endswith(" · Live: https://rf.example/s/a1b2c3d4e5f6"), replies[0])
        replies = await self.dispatch("!aisession 14:32:05")
        self.assertTrue(replies[0].endswith(" · https://bin/1"), replies[0])
        self.assertNotIn("Live:", replies[0])
        self.assertEqual(self.uploads[-1][0], "!ask conversation: Dec 6 14:32 (UTC), alice",
                         "a conversation without a thread id (older transcripts) still gets a paste")


class LiveHintTests(AsyncTestCase):
    async def test_park_ack_carries_the_live_link(self) -> None:
        set_env(self, SITE_PUBLIC_URL="https://rf.example")
        posted: list[str] = []

        async def send(text: str) -> None:
            posted.append(text)

        session = AskSession(CTX_FOR_HINTS, initial_question="q", reply_fn=send)
        updates = ChatUpdates(
            result=AskResult(reply=""), budget=AI_MAX_MESSAGE, reply_fn=lambda: send,
            transcript=Transcript(None, "ask", "0a0b0c0d0e0f", thread_id=LIVE_THREAD),
            research_live=lambda: True, session=session,
        )
        await updates.post("x" * 1200, "park")
        self.assertTrue(posted[0].endswith(" • Live: https://rf.example/s/a1b2c3d4e5f6"), "the thread's link, not the turn's")
        self.assertEqual(utf16_len(posted[0]), TWITCH_MAX_MESSAGE)


if __name__ == "__main__":
    unittest.main()
