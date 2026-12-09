"""Tests for previous-session reading (`bot/ai_help/session_store.py`).

Run with: uv run python -m unittest tests.test_ai_help_session_history

Covers the `SessionDigest` event roundtrip and privacy redaction, the hybrid
`SessionHistoryStore` (hot ring buffer, lazy disk backfill with a legacy
transcript fallback, channel isolation), the `session_list`/`session_read`
tools, the `recent_sessions` metadata hint, and an end-to-end follow-up `!ask`
that reads an earlier session's document through the service.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot.ai_help import data_agent as data_agent_module
from bot.ai_help.client import ToolError
from bot.ai_help.document import DOCUMENT_URL_PLACEHOLDER
from bot.ai_help.kb import KBStore, dump_note
from bot.ai_help.session_store import (
    MAX_HOT_SESSIONS_PER_CHANNEL,
    REDACTED_PRIVATE_NOTE,
    SessionDigest,
    SessionHistoryStore,
    make_session_history_tools,
)
from bot.ai_help.service import AiHelpService
from bot.ai_help.sync import SourceSyncer
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import AskContext
from bot.commands.global_context import GlobalContext
from bot.config import Settings
from database.models import Base, UserCredits
from tests.ai_help_fakes import ScriptedClient, calls, text
from tests.async_case import AsyncTestCase


def ctx_for(user: str, user_id: str, channel: str = "town1", cid: str = "100") -> AskContext:
    return AskContext(
        caller_username=user, caller_user_id=user_id, caller_role="user",
        channel_name=channel, channel_id=cid, is_managed_town=True, message_id=f"m-{user}",
    )


CTX_ALICE = ctx_for("alice", "1001")
CTX_BOB = ctx_for("bob", "2002")


def make_digest(session_id: str | None = None, **over: Any) -> SessionDigest:
    values: dict[str, Any] = dict(
        session_id=session_id or uuid.uuid4().hex[:8],
        trigger="ask",
        started_at="2026-12-02T10:00:00+00:00",
        finished_at=datetime.now(UTC).isoformat(),
        channel_name="town1",
        channel_id="100",
        caller_username="alice",
        caller_user_id="1001",
        question="best mining gear?",
        steers=["also crafting costs"],
        notes_read=["game/mining.md"],
        wiki_read=["wiki:sailing.md"],
        subagents=[{"task_id": "t1", "agent": "data", "title": "Mining gear", "state": "completed",
                    "summary": "Dragon pick.", "notes_written": []}],
        document_title="Mining Gear",
        document_content="# Mining Gear\n\n| Item | Bonus |\n| --- | --- |\n| Dragon Pick | +15% |",
        paste_url="https://bin.example/gear",
        interim_replies=["working on it"],
        final_reply="Dragon Pick is best: https://bin.example/gear",
        outcome_reason="answered",
    )
    values.update(over)
    return SessionDigest(**values)


class SessionDigestTests(unittest.TestCase):
    def test_event_roundtrip(self) -> None:
        digest = make_digest()
        restored = SessionDigest.from_event(digest.to_event())
        self.assertEqual(restored.session_id, digest.session_id)
        self.assertEqual(restored.question, digest.question)
        self.assertEqual(restored.steers, digest.steers)
        self.assertEqual(restored.notes_read, digest.notes_read)
        self.assertEqual(restored.wiki_read, digest.wiki_read)
        self.assertEqual(restored.subagents, digest.subagents)
        self.assertEqual(restored.document_title, digest.document_title)
        self.assertEqual(restored.document_content, digest.document_content)
        self.assertEqual(restored.paste_url, digest.paste_url)
        self.assertEqual(restored.final_reply, digest.final_reply)
        self.assertFalse(restored.has_private_caller_data)

    def test_redaction_only_for_other_viewers_of_private_sessions(self) -> None:
        digest = make_digest(
            has_private_caller_data=True,
            subagents=[{"task_id": "t1", "agent": "data", "title": "Check credits", "state": "completed",
                        "summary": "Alice has 12,345 credits.", "notes_written": []}],
        )
        same = digest.redacted_for("1001")
        self.assertIs(same, digest, "the caller's own session is never redacted")
        other = digest.redacted_for("2002")
        self.assertEqual(other.final_reply, REDACTED_PRIVATE_NOTE)
        self.assertEqual(other.interim_replies, [REDACTED_PRIVATE_NOTE])
        self.assertEqual(other.subagents[0]["summary"], REDACTED_PRIVATE_NOTE)
        self.assertIsNone(other.document_content)
        # A non-private session is readable by anyone in the channel.
        plain = make_digest()
        self.assertIs(plain.redacted_for("2002"), plain)


def rich_subagent(answer: str = "Alice has 12,345 credits.", minutes_ago: int = 12) -> dict[str, Any]:
    finished = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
    return {
        "task_id": "t1", "agent": "data", "title": "Credits", "state": "completed",
        "summary": answer, "notes_written": [], "task": "Look up alice's credits.",
        "town": "town1", "target_user": "alice", "child_session_id": "child1", "finished_at": finished,
        "runs": [
            {"question": "Look up alice's credits.", "answer": "Alice has 12,000 credits.",
             "state": "completed", "finished_at": finished},
            {"question": "And her scrolls?", "answer": answer, "state": "completed", "finished_at": finished},
        ],
    }


class RichDigestTests(AsyncTestCase):
    """Subagent entries with every run's answer: redaction, back-compat, search, ages."""

    def test_redaction_hides_run_answers_but_keeps_briefs(self) -> None:
        digest = make_digest(has_private_caller_data=True, subagents=[rich_subagent()])
        other = digest.redacted_for("2002")
        entry = other.subagents[0]
        self.assertEqual(entry["summary"], REDACTED_PRIVATE_NOTE)
        self.assertEqual([r["answer"] for r in entry["runs"]], [REDACTED_PRIVATE_NOTE] * 2)
        self.assertEqual([r["question"] for r in entry["runs"]], ["Look up alice's credits.", "And her scrolls?"])
        self.assertEqual(entry["task"], "Look up alice's credits.")
        self.assertEqual(digest.subagents[0]["runs"][0]["answer"], "Alice has 12,000 credits.",
                         "redaction copies, never mutates the stored digest")

    async def test_old_digest_without_new_keys_loads_and_reads(self) -> None:
        old_event = make_digest().to_event()
        old_event["subagents"] = [{"task_id": "t1", "agent": "data", "title": "Mining gear",
                                   "state": "completed", "summary": "Dragon pick.", "notes_written": []}]
        old = SessionDigest.from_event(old_event)
        self.assertEqual(old.subagents[0]["summary"], "Dragon pick.")
        self.assertIs(old.redacted_for("2002"), old)
        private = SessionDigest.from_event({**old_event, "has_private_caller_data": True})
        self.assertEqual(private.redacted_for("2002").subagents[0]["summary"], REDACTED_PRIVATE_NOTE)

        store = SessionHistoryStore(None)
        __ = store.record(old)
        out = await store.read_session(old.session_id, CTX_ALICE)
        self.assertEqual(out["subagents"][0]["summary"], "Dragon pick.")
        self.assertNotIn("runs", out["subagents"][0])
        self.assertEqual(len(await store.list_sessions(query="mining")), 1)

    async def test_search_finds_a_word_only_in_a_run_answer(self) -> None:
        store = SessionHistoryStore(None)
        digest = make_digest(subagents=[rich_subagent(answer="Alice holds 3 teleport scrolls.")])
        __ = store.record(digest)
        found = await store.list_sessions(query="teleport")
        self.assertEqual([s["session_id"] for s in found], [digest.session_id])

        private = make_digest(has_private_caller_data=True,
                              subagents=[rich_subagent(answer="Alice holds 7 raid scrolls.")])
        __ = store.record(private)
        self.assertEqual(await store.list_sessions(query="raid scrolls", reader_user_id="2002"), [],
                         "other viewers can't probe a private run answer")
        self.assertEqual(len(await store.list_sessions(query="raid scrolls", reader_user_id="1001")), 1)

    async def test_session_read_shows_run_ages_and_can_skip_children(self) -> None:
        store = SessionHistoryStore(None)
        digest = make_digest(subagents=[rich_subagent(minutes_ago=12)])
        __ = store.record(digest)
        out = await store.read_session(digest.session_id, CTX_ALICE)
        runs = out["subagents"][0]["runs"]
        self.assertEqual([r["age"] for r in runs], ["12m ago", "12m ago"])
        self.assertEqual(runs[1]["answer"], "Alice has 12,345 credits.")
        self.assertEqual(out["subagents"][0]["child_session_id"], "child1")
        self.assertIn("age", out)

        tools = {t.name: t for t in make_session_history_tools(store, CTX_ALICE)}
        self.assertIn("include_subagents", tools["session_read"].parameters["properties"])
        bare = await tools["session_read"].handler(session_id=digest.session_id, include_subagents=False)
        child = bare["subagents"][0]
        self.assertNotIn("runs", child)
        self.assertNotIn("summary", child)
        self.assertEqual(child["task"], "Look up alice's credits.")

    async def test_recent_sessions_reply_is_redacted_for_other_viewers(self) -> None:
        store = SessionHistoryStore(None)
        __ = store.record(make_digest(has_private_caller_data=True, final_reply="You have 12,345 credits. " * 10))
        alice = (await store.recent_sessions("1001"))[0]
        self.assertEqual(alice["reply"], " ".join(("You have 12,345 credits. " * 10).split()))
        bob = (await store.recent_sessions("2002"))[0]
        self.assertEqual(bob["reply"], REDACTED_PRIVATE_NOTE)


class StoreBufferTests(AsyncTestCase):
    async def test_record_list_and_filters(self) -> None:
        store = SessionHistoryStore(None)
        __ = store.record(make_digest(question="best mining gear?"))
        __ = store.record(make_digest(question="sailing exp formula", caller_username="bob", caller_user_id="2002",
                                       document_title=None, document_content=None, paste_url=None,
                                       subagents=[{"task_id": "t1", "agent": "researcher", "title": "Sailing exp",
                                                   "state": "completed", "summary": "level x 25",
                                                   "notes_written": []}],
                                       final_reply="Sailing exp is level x 25."))
        __ = store.record(make_digest(question="dungeon loot", document_title=None, document_content=None,
                                       paste_url=None, subagents=[], final_reply="3 rolls per boss."))

        all_sessions = await store.list_sessions()
        self.assertEqual(len(all_sessions), 3)
        self.assertEqual(all_sessions[0]["question"], "dungeon loot", "newest first")

        mining = await store.list_sessions(query="mining")
        self.assertEqual(len(mining), 1)
        self.assertEqual(mining[0]["question"], "best mining gear?")
        self.assertTrue(mining[0]["has_document"])
        self.assertEqual(mining[0]["document_title"], "Mining Gear")

        bobs = await store.list_sessions(caller="bob")
        self.assertEqual([s["caller"] for s in bobs], ["bob"])
        self.assertEqual(len(await store.list_sessions(limit=2)), 2)

        # Every channel's sessions are visible, each with its channel.
        self.assertEqual({s["channel"] for s in all_sessions}, {"#town1"})
        out = await store.read_session(
            all_sessions[0]["session_id"], ctx_for("bob", "2002", channel="town2", cid="200"),
        )
        self.assertEqual(out["channel"], "#town1")
        self.assertEqual(out["question"], "dungeon loot")

    async def test_sessions_of_other_channels_are_listed_with_their_channel(self) -> None:
        store = SessionHistoryStore(None)
        earlier = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        __ = store.record(make_digest(question="asked in town1", finished_at=earlier))
        __ = store.record(make_digest(question="asked in town2", channel_name="town2", channel_id="200"))
        listed = await store.list_sessions()
        self.assertEqual(
            [(s["question"], s["channel"]) for s in listed],
            [("asked in town2", "#town2"), ("asked in town1", "#town1")],
        )
        recent = await store.recent_sessions("1001")
        self.assertEqual({r["channel"] for r in recent}, {"#town1", "#town2"})
        tools = {t.name: t for t in make_session_history_tools(store, CTX_ALICE)}
        result = await tools["session_list"].handler()
        self.assertEqual([s["channel"] for s in result["sessions"]], ["#town2", "#town1"])
        read = await tools["session_read"].handler(session_id=listed[0]["session_id"])
        self.assertEqual(read["channel"], "#town2")

    async def test_recent_sessions_prefers_callers_own(self) -> None:
        store = SessionHistoryStore(None)
        __ = store.record(make_digest(question="bob asks", caller_username="bob", caller_user_id="2002"))
        __ = store.record(make_digest(question="alice asks"))
        __ = store.record(make_digest(question="alice asks again"))
        recent = await store.recent_sessions("1001")
        self.assertEqual(len(recent), 3)
        self.assertEqual(recent[0]["question"], "alice asks again", "caller's own sessions come first")
        self.assertEqual(recent[1]["question"], "alice asks")
        self.assertEqual(recent[2]["caller"], "bob")
        self.assertTrue(recent[0]["has_document"])
        self.assertEqual(recent[0]["paste_url"], "https://bin.example/gear")

    async def test_recent_sessions_age_window(self) -> None:
        now = [datetime.now(UTC).timestamp()]
        store = SessionHistoryStore(None, now=lambda: now[0])
        __ = store.record(make_digest(finished_at=datetime.now(UTC).isoformat()))
        stale = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
        __ = store.record(make_digest(question="stale question", finished_at=stale))
        recent = await store.recent_sessions("1001", max_age_s=7200)
        self.assertEqual([r["question"] for r in recent], ["best mining gear?"])

    async def test_read_session_full_digest_with_paginated_document(self) -> None:
        store = SessionHistoryStore(None)
        digest = make_digest(document_content="\n".join(f"line {i}" for i in range(1, 31)))
        __ = store.record(digest)
        out = await store.read_session(digest.session_id, CTX_ALICE)
        self.assertEqual(out["question"], "best mining gear?")
        self.assertEqual(out["steers"], ["also crafting costs"])
        self.assertEqual(out["subagents"][0]["title"], "Mining gear")
        self.assertEqual(out["notes_read"], ["game/mining.md"])
        self.assertEqual(out["final_reply"], digest.final_reply)
        self.assertIn("historical reference", out["note"])
        self.assertEqual(out["document"]["total_lines"], 30)
        page = await store.read_session(digest.session_id, CTX_ALICE, doc_start_line=5, doc_end_line=10)
        self.assertEqual(page["document"]["showing_lines"], "5-10")
        self.assertEqual(page["document"]["content"], "\n".join(f"line {i}" for i in range(5, 11)))
        with self.assertRaises(ToolError):
            __ = await store.read_session(digest.session_id, CTX_ALICE, doc_start_line=10, doc_end_line=5)
        with self.assertRaises(ToolError):
            __ = await store.read_session("missing", CTX_ALICE)

    async def test_read_session_redacts_private_data_for_other_viewers(self) -> None:
        store = SessionHistoryStore(None)
        digest = make_digest(
            has_private_caller_data=True,
            final_reply="You have 12,345 credits.",
            subagents=[{"task_id": "t1", "agent": "data", "title": "Credits", "state": "completed",
                        "summary": "Alice has 12,345 credits.", "notes_written": []}],
        )
        __ = store.record(digest)
        # Other viewers cannot see or query-probe the private reply via session_list.
        bob_list = await store.list_sessions(reader_user_id=CTX_BOB.caller_user_id)
        self.assertEqual(bob_list[0]["reply"], REDACTED_PRIVATE_NOTE)
        self.assertEqual(
            await store.list_sessions(query="12,345", reader_user_id=CTX_BOB.caller_user_id),
            [],
        )
        # Original caller still sees everything.
        alice_list = await store.list_sessions(query="12,345", reader_user_id=CTX_ALICE.caller_user_id)
        self.assertEqual(len(alice_list), 1)

        bob_view = await store.read_session(digest.session_id, CTX_BOB)
        self.assertTrue(bob_view["private_data_omitted"])
        self.assertEqual(bob_view["final_reply"], REDACTED_PRIVATE_NOTE)
        self.assertEqual(bob_view["subagents"][0]["summary"], REDACTED_PRIVATE_NOTE)
        self.assertNotIn("document", bob_view)
        self.assertEqual(bob_view["question"], "best mining gear?")
        alice_view = await store.read_session(digest.session_id, CTX_ALICE)
        self.assertEqual(alice_view["final_reply"], "You have 12,345 credits.")
        self.assertEqual(alice_view["subagents"][0]["summary"], "Alice has 12,345 credits.")
        self.assertNotIn("private_data_omitted", alice_view)

    async def test_ring_buffer_is_capped_per_channel(self) -> None:
        store = SessionHistoryStore(None)
        for i in range(MAX_HOT_SESSIONS_PER_CHANNEL + 5):
            __ = store.record(make_digest(question=f"question {i}"))
        with store._lock:
            buffered = len(store._hot["100"])
        self.assertEqual(buffered, MAX_HOT_SESSIONS_PER_CHANNEL)
        listed = await store.list_sessions()
        self.assertEqual(listed[0]["question"], f"question {MAX_HOT_SESSIONS_PER_CHANNEL + 4}")


class DiskBackfillTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    def day_dir(self, day: str | None = None) -> Path:
        folder = self.base / "logs" / (day or datetime.now(UTC).strftime("%Y-%m-%d"))
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    async def test_transcript_digest_survives_store_restart(self) -> None:
        transcript = Transcript(
            self.base / "logs", "ask",
            channel="town1", caller="alice", channel_id="100", caller_user_id="1001",
            question="best mining gear?",
        )
        digest = SessionDigest(
            session_id=transcript.session_id, trigger="ask",
            started_at=transcript.started.isoformat(), finished_at=datetime.now(UTC).isoformat(),
            channel_name="town1", channel_id="100", caller_username="alice", caller_user_id="1001",
            question="best mining gear?", final_reply="Dragon Pick.", outcome_reason="answered",
            document_title="Gear", document_content="# Gear\n\n| a |\n| --- |\n| 1 |",
        )
        transcript.event("session_digest", **digest.to_event())
        await transcript.close("Dragon Pick.")

        fresh = SessionHistoryStore(self.base / "logs")
        listed = await fresh.list_sessions()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["session_id"], transcript.session_id)
        out = await fresh.read_session(transcript.session_id, CTX_ALICE)
        self.assertEqual(out["final_reply"], "Dragon Pick.")
        self.assertEqual(out["document"]["content"], "# Gear\n\n| a |\n| --- |\n| 1 |")

    async def test_recent_sessions_hint_survives_store_restart(self) -> None:
        transcript = Transcript(
            self.base / "logs", "ask",
            channel="town1", caller="alice", channel_id="100", caller_user_id="1001",
            question="best mining gear?",
        )
        digest = SessionDigest(
            session_id=transcript.session_id, trigger="ask",
            started_at=transcript.started.isoformat(), finished_at=datetime.now(UTC).isoformat(),
            channel_name="town1", channel_id="100", caller_username="alice", caller_user_id="1001",
            question="best mining gear?", final_reply="Dragon Pick.", outcome_reason="answered",
        )
        transcript.event("session_digest", **digest.to_event())
        await transcript.close("Dragon Pick.")

        fresh = SessionHistoryStore(self.base / "logs")
        __ = fresh.record(make_digest(question="newer hot question", caller_username="bob", caller_user_id="2002"))
        recent = await fresh.recent_sessions("2002")
        self.assertEqual([r["question"] for r in recent], ["newer hot question", "best mining gear?"])
        self.assertEqual(recent[1]["session_id"], transcript.session_id)
        self.assertEqual(recent[1]["reply"], "Dragon Pick.")

    async def test_legacy_transcript_without_digest_is_reconstructed(self) -> None:
        day = self.day_dir()
        records = [
            {"kind": "header", "session_id": "legacy1", "trigger": "ask", "started_at": "2026-12-01T10:00:00+00:00",
             "channel": "town1", "caller": "alice", "question": "old mining question"},
            {"kind": "preliminary_reply", "text": "checking mining"},
            {"kind": "steer", "text": "add crafting costs"},
            {"kind": "interim_ack", "text": "adding crafting costs"},
            {"kind": "tool_call", "agent": "orchestrator", "tool": "kb_read", "arguments": {"paths": ["game/mining.md"]}},
            {"kind": "tool_call", "agent": "orchestrator", "tool": "wiki_read", "arguments": {"page": "sailing"}},
            {"kind": "side_effect", "what": "paste", "url": "https://bin.example/old", "title": "Old Doc"},
            {"kind": "footer", "duration_s": 2.0, "steps": 3, "final_reply": "old answer"},
        ]
        path = day / "1030000_ask_legacy1.jsonl"
        __ = path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")

        store = SessionHistoryStore(self.base / "logs")
        listed = await store.list_sessions()
        self.assertEqual([s["session_id"] for s in listed], ["legacy1"])
        out = await store.read_session("legacy1", CTX_ALICE)
        self.assertEqual(out["question"], "old mining question")
        self.assertEqual(out["steers"], ["add crafting costs"])
        self.assertEqual(out["interim_replies"], ["checking mining", "adding crafting costs"])
        self.assertEqual(out["notes_read"], ["game/mining.md"])
        self.assertEqual(out["wiki_read"], ["sailing"])
        self.assertEqual(out["paste_url"], "https://bin.example/old")
        self.assertEqual(out["document_title"], "Old Doc")
        self.assertEqual(out["final_reply"], "old answer")
        self.assertEqual(out["outcome_reason"], "answered")

    async def test_invalidation_transcripts_and_old_days_are_skipped(self) -> None:
        day = self.day_dir()
        inv = day / "1040000_invalidation_inv1.jsonl"
        __ = inv.write_text(json.dumps({"kind": "header", "session_id": "inv1"}) + "\n", encoding="utf-8")
        old = self.day_dir("2020-01-01")
        __ = (old / "1050000_ask_old1.jsonl").write_text(
            json.dumps({"kind": "header", "session_id": "old1", "channel": "town1", "question": "too old"}) + "\n",
            encoding="utf-8",
        )
        store = SessionHistoryStore(self.base / "logs", lookback_days=7)
        self.assertEqual(await store.list_sessions(), [])


class SessionToolsTests(AsyncTestCase):
    async def test_session_list_and_read_tools_cover_every_channel(self) -> None:
        store = SessionHistoryStore(None)
        mine = make_digest(question="my mining gear question")
        other_channel = make_digest(question="other channel", channel_name="town9", channel_id="900")
        bobs = make_digest(question="bob's fishing spots", caller_username="bob", caller_user_id="2002")
        for digest in (mine, other_channel, bobs):
            __ = store.record(digest)

        tools = {t.name: t for t in make_session_history_tools(store, CTX_ALICE)}
        listed = await tools["session_list"].handler()
        self.assertEqual(listed["count"], 3)
        by_id = {s["session_id"]: s for s in listed["sessions"]}
        self.assertEqual(by_id[other_channel.session_id]["channel"], "#town9")

        mine_only = await tools["session_list"].handler(caller="me")
        self.assertEqual([s["caller"] for s in mine_only["sessions"]], ["alice", "alice"])

        read_other = await tools["session_read"].handler(session_id=other_channel.session_id)
        self.assertEqual(read_other["channel"], "#town9")

        hits = await tools["session_list"].handler(query="fishing")
        self.assertEqual([s["caller"] for s in hits["sessions"]], ["bob"])

        read = await tools["session_read"].handler(session_id=mine.session_id)
        self.assertEqual(read["question"], "my mining gear question")
        self.assertIn("document", read)

        with self.assertRaises(ToolError) as err_ctx:
            __ = await tools["session_read"].handler(session_id="nope", include_document=False)
        self.assertIn("No earlier session", str(err_ctx.exception))


def _write_kb_note(root: Path, rel: str, title: str, summary: str, body: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    __ = target.write_text(dump_note({"title": title, "summary": summary}, body), encoding="utf-8")


class FakeTown:
    """The minimal town surface `get_town_bot_state` needs."""

    channel_name = "town1"
    channel_id = "100"
    event_text = "Idle."
    scroll_queue: list[Any] = []
    scroll_in_use = None

    def is_restarting(self) -> bool:
        return False


class ServiceHistoryIntegrationTests(AsyncTestCase):
    """End-to-end: the service records digests and later asks can read them back."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.kb_root = self.base / "kb"
        _write_kb_note(self.kb_root, "game/mining.md", "Mining", "Mining basics.", "Use the best pick.")
        self.kb = KBStore(self.kb_root)
        (self.kb_root / "INDEX.md").write_text(
            KBStore.build_index(self.kb.list_notes_sync()), encoding="utf-8",
        )
        settings = Settings(
            ai_help_enabled=True,
            opencode_api_key="key",
            ai_help_orchestrator_model="small",
            ai_help_data_model="tiny",
            ai_help_kb_dir=str(self.kb_root),
            ai_help_transcripts_dir=str(self.base / "logs"),
            ai_help_chat_log_enabled=False,
            ai_help_frontend_timeout_seconds=10,
            ai_help_update_nudge_seconds=0.0,
        )
        self.client = ScriptedClient({"small": [], "tiny": []})
        self.gctx = GlobalContext()
        self.gctx.ravenfall_manager = SimpleNamespace(channels=[FakeTown()])
        self.service = AiHelpService(
            settings, self.gctx, channelbot_root=self.base,
            client=self.client, syncer=SourceSyncer([]),
        )
        self.paste_patch = mock.patch(
            "bot.ai_help.service.upload_to_bin", new=mock.AsyncMock(return_value="https://bin.example/doc1"),
        )
        self.paste_patch.start()

    async def asyncTearDown(self) -> None:
        self.paste_patch.stop()
        self.tmp.cleanup()

    async def test_ask_records_digest_and_followup_reads_it_back(self) -> None:
        self.client.script["small"] += [
            calls(("document", {"action": "write", "title": "Mining Gear",
                                "content": "# Mining Gear\n\n| Item | Bonus |\n| --- | --- |\n| Dragon Pick | +15% |"})),
            text(f"Full mining gear table: {DOCUMENT_URL_PLACEHOLDER}"),
        ]
        first = await self.service.ask(CTX_ALICE, "best mining gear?")
        self.assertEqual(first.reply, "Full mining gear table: https://bin.example/doc1")

        # The digest is in the hot store and in the transcript before the footer.
        listed = await self.service.session_history.list_sessions()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["session_id"], first.session_id)
        self.assertTrue(listed[0]["has_document"])
        transcript_path = next((self.base / "logs").rglob(f"*_{first.session_id}.jsonl"))
        records = [json.loads(line) for line in transcript_path.read_text(encoding="utf-8").splitlines()]
        kinds = [r["kind"] for r in records]
        self.assertEqual(kinds, [
            "header", "llm_usage", "tool_call", "llm_usage", "side_effect", "thread_saved", "session_digest", "footer",
        ])
        digest_record = next(r for r in records if r["kind"] == "session_digest")
        self.assertEqual(digest_record["channel_id"], "100")
        self.assertEqual(digest_record["caller_user_id"], "1001")
        self.assertEqual(digest_record["document_title"], "Mining Gear")
        self.assertIn("| Dragon Pick | +15% |", digest_record["document_content"])
        self.assertEqual(digest_record["final_reply"], first.reply)

        # The follow-up ask sees the recent_sessions hint and reads the earlier session.
        self.client.script["small"] += [
            calls(("session_read", {"session_id": first.session_id})),
            calls(("document", {"action": "write", "title": "Mining Gear with costs",
                                "content": "# Mining Gear\n\n| Item | Bonus | Cost |\n| --- | --- | --- |\n"
                                           "| Dragon Pick | +15% | 2000 |"})),
            text(f"Added crafting costs to your table: {DOCUMENT_URL_PLACEHOLDER}"),
        ]
        second = await self.service.ask(CTX_ALICE, "add crafting costs to that table")
        self.assertEqual(second.reply, "Added crafting costs to your table: https://bin.example/doc1")

        meta = json.loads(self.client.requests[2]["messages"][1]["content"].split("\n", 1)[1])
        self.assertIn("recent_sessions", meta)
        self.assertEqual(meta["recent_sessions"][0]["session_id"], first.session_id)
        self.assertEqual(meta["recent_sessions"][0]["caller"], "alice")
        self.assertTrue(meta["recent_sessions"][0]["has_document"])
        read_result = self.client.tool_results(3)[0]
        self.assertEqual(read_result["document_title"], "Mining Gear")
        self.assertIn("| Dragon Pick | +15% |", read_result["document"]["content"])

        # Both sessions are now listed, newest first, with their channel.
        listed = await self.service.session_history.list_sessions()
        self.assertEqual(len(listed), 2)
        self.assertEqual(listed[0]["session_id"], second.session_id)
        self.assertEqual(listed[0]["channel"], "#town1")

    async def test_private_credit_session_is_redacted_for_other_viewers(self) -> None:
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as session:
            session.add(UserCredits(user_id=1001, credits=12_345))
            await session.commit()

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(engine) as session:
                yield session

        multichat_ok = {"status": 200, "data": {"towns": {}, "last_updated": time.time()}}
        self.client.script["small"] += [
            calls(("delegate_task", {"agent": "data", "title": "My credits",
                                     "task": "What are my credits?", "mode": "wait"})),
            text("You have 12,345 credits."),
        ]
        self.client.script["tiny"] += [
            calls(("get_town_bot_state", {"channel": "town1"})),
            text("You have 12,345 credits."),
        ]
        with (
            mock.patch.object(data_agent_module, "get_async_session", session_factory),
            mock.patch.object(data_agent_module.multichat_command, "get_desync_info",
                             mock.AsyncMock(return_value=multichat_ok)),
            mock.patch.object(data_agent_module.multichat_command, "get_scroll_counts",
                             mock.AsyncMock(return_value={"status": 200, "data": {}})),
            mock.patch.object(data_agent_module.multichat_command, "get_char_coins",
                             mock.AsyncMock(return_value={"status": 200, "data": []})),
            mock.patch.object(data_agent_module.multichat_command, "get_char_items",
                             mock.AsyncMock(return_value={"status": 200, "data": []})),
        ):
            first = await self.service.ask(CTX_ALICE, "what are my credits?")
        await engine.dispose()
        self.assertEqual(first.reply, "You have 12,345 credits.")

        listed = await self.service.session_history.list_sessions()
        self.assertEqual(len(listed), 1)
        bob_tools = make_session_history_tools(self.service.session_history, CTX_BOB)
        bob_view = await bob_tools[1].handler(session_id=first.session_id)
        self.assertTrue(bob_view["private_data_omitted"], "the credits reply is hidden from bob")
        self.assertEqual(bob_view["final_reply"], REDACTED_PRIVATE_NOTE)
        self.assertEqual(bob_view["subagents"][0]["runs"][0]["answer"], REDACTED_PRIVATE_NOTE)
        self.assertEqual(bob_view["subagents"][0]["runs"][0]["question"], "What are my credits?")
        alice_tools = make_session_history_tools(self.service.session_history, CTX_ALICE)
        alice_view = await alice_tools[1].handler(session_id=first.session_id)
        self.assertEqual(alice_view["final_reply"], "You have 12,345 credits.")
        self.assertNotIn("private_data_omitted", alice_view)
        self.assertEqual(alice_view["subagents"][0]["runs"][0]["answer"], "You have 12,345 credits.")

        # The data child's get_town_bot_state call is in its own transcript, yet the
        # parent's digest is still flagged private.
        logs = self.base / "logs"
        child_session_id = alice_view["subagents"][0]["child_session_id"]
        self.assertTrue(list(logs.rglob(f"*_data_{child_session_id}.jsonl")))
        parent_path = next(logs.rglob(f"*_ask_{first.session_id}.jsonl"))
        records = [json.loads(line) for line in parent_path.read_text(encoding="utf-8").splitlines()]
        self.assertNotIn("get_town_bot_state",
                         [r.get("tool") for r in records if r["kind"] == "tool_call"],
                         "the lookup only lands in the child's transcript")
        digest_record = next(r for r in records if r["kind"] == "session_digest")
        self.assertTrue(digest_record["has_private_caller_data"])


if __name__ == "__main__":
    unittest.main()
