"""Tests for trusted bot memories (two-tier + auto-expiry) and knowledge audits."""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.ai_help.kb import KBStore
from bot.ai_help.memory import (
    GLOBAL_SCOPE,
    MAX_ALWAYS_PER_SCOPE,
    MemoryError,
    MemoryStore,
    format_memories_for_prompt,
)
from bot.ai_help.orchestrator import Orchestrator
from bot.ai_help.researcher import CodeResearcher, ResearchJob, ResearchQueue
from bot.ai_help.sandbox import SourceSandbox
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import AskContext, Requester, ResearchTicket
from database.models import Base
from tests.ai_help_fakes import ScriptedClient, calls, make_repo, text


class _MemoryDBMixin:
    """Provides an isolated in-memory SQLite database and fake UTC clock."""

    async def _setup_db(self) -> None:
        self._engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self._maker = async_sessionmaker(self._engine, expire_on_commit=False)
        self.now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

        @asynccontextmanager
        async def session_factory() -> AsyncGenerator[AsyncSession, None]:
            async with self._maker() as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

        self.store = MemoryStore(session_factory=session_factory, clock=lambda: self.now)

    async def _teardown_db(self) -> None:
        await self._engine.dispose()


class TestMemoryStore(_MemoryDBMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await self._setup_db()

    async def asyncTearDown(self) -> None:
        await self._teardown_db()

    async def test_two_tiers_and_prompt_formatting(self) -> None:
        always = await self.store.save(
            scope="chan1", kind="always", topic="Pirate voice", content="Talk like a pirate.", actor="mod1",
        )
        recall = await self.store.save(
            scope="chan1", kind="recall", topic="Auto-join coin bug",
            content="There is an epic bug with auto-joining where it doesn't take your coins.", actor="mod1",
        )
        __ = await self.store.save(
            scope="chan2", kind="always", topic="Other channel", content="Should not appear in chan1.", actor="mod2",
        )
        glob = await self.store.save(
            scope=GLOBAL_SCOPE, kind="recall", topic="Discord", content="Join at discord.gg/example", actor="admin",
        )

        entries = await self.store.list_for_channel("chan1")
        self.assertEqual([e.id for e in entries], [always.id, recall.id, glob.id])

        prompt = format_memories_for_prompt(entries)
        self.assertIn("Talk like a pirate.", prompt)
        self.assertIn(f"#{recall.id} Auto-join coin bug", prompt)
        self.assertNotIn("doesn't take your coins", prompt)
        self.assertIn(f"#{glob.id} Discord (global)", prompt)
        self.assertNotIn("Other channel", prompt)

        fetched = await self.store.read_by_ids("chan1", [recall.id, 9999])
        self.assertIn("doesn't take your coins", fetched[str(recall.id)]["content"])
        self.assertIn("error", fetched["9999"])

        hits = await self.store.search("chan1", "auto join coins")
        self.assertEqual(hits[0]["id"], recall.id)

    async def test_shared_trusted_overwrite_and_promote(self) -> None:
        first = await self.store.save(
            scope="chan1", kind="recall", topic="Schedule", content="Streams at 7pm.", actor="trusted_a",
        )
        updated = await self.store.update(
            first.id,
            allowed_scopes={"chan1"},
            actor="trusted_b",
            kind="always",
            content="Streams at 8pm.",
        )
        self.assertEqual(updated.created_by, "trusted_a")
        self.assertEqual(updated.updated_by, "trusted_b")
        self.assertEqual(updated.kind, "always")
        self.assertEqual(updated.content, "Streams at 8pm.")

    async def test_auto_expiry_relative_and_absolute(self) -> None:
        rel = await self.store.save(
            scope="chan1",
            kind="always",
            topic="Stream downtime",
            content="Stream will be down for 5 hours for maintenance.",
            actor="mod1",
            expires_in_minutes=300,
        )
        abs_entry = await self.store.save(
            scope="chan1",
            kind="recall",
            topic="Temp event",
            content="Special giveaway ends at 18:00 UTC.",
            actor="mod1",
            expires_at="2026-12-02T18:00:00Z",
        )
        self.assertEqual(rel.expires_at, self.now + timedelta(hours=5))
        self.assertEqual(abs_entry.expires_at, datetime(2026, 12, 2, 18, 0, 0, tzinfo=UTC))

        # Still active at +4h
        self.now = self.now + timedelta(hours=4)
        active = await self.store.list_for_channel("chan1")
        self.assertEqual({e.id for e in active}, {rel.id, abs_entry.id})

        # At +5h, rel expires and is pruned; abs_entry still active
        self.now = self.now + timedelta(hours=1)
        active = await self.store.list_for_channel("chan1")
        self.assertEqual([e.id for e in active], [abs_entry.id])

        # Clear expiry on abs_entry before it expires -> survives past 18:00 UTC
        cleared = await self.store.update(
            abs_entry.id, allowed_scopes={"chan1"}, actor="mod1", clear_expiry=True,
        )
        self.assertIsNone(cleared.expires_at)
        self.now = self.now + timedelta(hours=10)
        active = await self.store.list_for_channel("chan1")
        self.assertEqual([e.id for e in active], [abs_entry.id])

    async def test_expiry_validation_and_caps(self) -> None:
        with self.assertRaises(MemoryError):
            __ = await self.store.save(
                scope="chan1", kind="recall", topic="Past", content="Already gone",
                actor="mod1", expires_at="2026-12-01T00:00:00Z",
            )
        with self.assertRaises(MemoryError):
            __ = await self.store.save(
                scope="chan1", kind="recall", topic="Both", content="Conflict",
                actor="mod1", expires_at="2026-12-03T00:00:00Z", expires_in_minutes=60,
            )
        for i in range(MAX_ALWAYS_PER_SCOPE):
            __ = await self.store.save(
                scope="chan1", kind="always", topic=f"Rule {i}", content=f"Content {i}", actor="mod1",
            )
        with self.assertRaises(MemoryError):
            __ = await self.store.save(
                scope="chan1", kind="always", topic="Overflow", content="Too many", actor="mod1",
            )


class TestOrchestratorMemoryAndAudit(_MemoryDBMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await self._setup_db()
        self.tmp = tempfile.TemporaryDirectory()
        self.kb = KBStore(Path(self.tmp.name) / "kb")
        await self.kb.ensure_repo()
        __ = await self.kb.write_note(
            "game/dungeons.md",
            title="Dungeons",
            summary="Joining and rewards.",
            body="Auto-join costs 5000 coins.",
            sources=["ravenfall_legacy:Assets/Scripts/Dungeon/DungeonManager.cs"],
            updated_by="researcher",
            commit_message="kb: add dungeons",
        )

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()
        await self._teardown_db()

    def _ctx(self, *, is_trusted: bool = False, role: str = "user", username: str = "viewer") -> AskContext:
        return AskContext(
            caller_username=username,
            caller_user_id="100",
            caller_role=role,
            channel_name="abrokecube",
            channel_id="chan1",
            is_managed_town=True,
            is_trusted=is_trusted,
        )

    async def test_untrusted_viewer_recalls_memory_and_cannot_write(self) -> None:
        bug = await self.store.save(
            scope="chan1",
            kind="recall",
            topic="Auto-join coin bug",
            content="There is an epic bug where auto-join doesn't take your coins.",
            actor="mod1",
        )
        __ = await self.store.save(
            scope="chan1", kind="always", topic="Pirate mode", content="Talk like a pirate.", actor="mod1",
        )
        client = ScriptedClient([
            calls(("memory_read", {"ids": [bug.id]})),
            text("Ahoy! There be a known bug where auto-join doesn't take yer coins!"),
        ])
        orch = Orchestrator(client, "small", self.kb, memory=self.store)
        res = await orch.ask(
            self._ctx(is_trusted=False),
            "does auto join take my coins?",
            Transcript(None, "ask"),
            now=self.now.timestamp(),
        )
        self.assertIn("Ahoy", res.reply)
        tools_seen = client.requests[0]["tools"]
        self.assertIn("memory_read", tools_seen)
        self.assertIn("memory_search", tools_seen)
        self.assertIn("get_current_time", tools_seen)
        self.assertNotIn("memory_save", tools_seen)
        self.assertNotIn("memory_update", tools_seen)
        self.assertNotIn("memory_delete", tools_seen)

    async def test_trusted_member_saves_expiring_memory_and_other_overwrites(self) -> None:
        client = ScriptedClient([
            calls(("memory_save", {
                "topic": "Stream downtime",
                "content": "Stream will be down for 5 hours starting 12:00 UTC for maintenance.",
                "kind": "always",
                "expires_in_minutes": 300,
            })),
            text("Got it, I'll remember the 5-hour downtime until 17:00 UTC."),
        ])
        orch = Orchestrator(client, "small", self.kb, memory=self.store)
        tr1 = Transcript(None, "ask")
        res = await orch.ask(
            self._ctx(is_trusted=True, role="user", username="regular_a"),
            "hey the stream will be down for 5 hours starting now for maintenance",
            tr1,
            now=self.now.timestamp(),
        )
        self.assertIn("17:00 UTC", res.reply)
        self.assertTrue(all(e.get("error") is None for e in tr1.events if e["kind"] == "tool_call"))
        entries = await self.store.list_for_channel("chan1")
        self.assertEqual(len(entries), 1)
        mem_id = entries[0].id
        self.assertEqual(entries[0].expires_at, self.now + timedelta(hours=5))

        # Another trusted member overwrites it
        client2 = ScriptedClient([
            calls(("memory_update", {
                "id": mem_id,
                "content": "Maintenance finished early, stream is back up!",
                "expires_in_minutes": 30,
            })),
            text("Updated that notice!"),
        ])
        orch2 = Orchestrator(client2, "small", self.kb, memory=self.store)
        tr2 = Transcript(None, "ask")
        __ = await orch2.ask(
            self._ctx(is_trusted=True, role="moderator", username="mod_b"),
            "update the downtime note, maintenance finished early",
            tr2,
            now=self.now.timestamp(),
        )
        self.assertTrue(all(e.get("error") is None for e in tr2.events if e["kind"] == "tool_call"))
        entries = await self.store.list_for_channel("chan1")
        self.assertEqual(entries[0].updated_by, "mod_b")
        self.assertIn("finished early", entries[0].content)

    async def test_orchestrator_requests_knowledge_audit(self) -> None:
        recorded: list[tuple[str, str, str | None]] = []

        def fake_audit(topic, issue, path, ctx, q, sid):
            recorded.append((topic, issue, path))
            return ResearchTicket("queued", "aud1", 1)

        client = ScriptedClient([
            calls(("request_knowledge_audit", {
                "topic": "dungeon auto-join cost",
                "suspected_issue": "User says auto-join cost might not be 5000 coins",
                "existing_note_path": "game/dungeons.md",
            })),
            text("I'm double-checking the game code on dungeon auto-join and will report back."),
        ])
        orch = Orchestrator(client, "small", self.kb, audit=fake_audit)
        res = await orch.ask(
            self._ctx(is_trusted=False),
            "audit your knowledge on dungeons, I think auto-join cost changed",
            Transcript(None, "ask"),
        )
        self.assertIsNotNone(res.research)
        self.assertEqual(res.research.status, "queued")
        self.assertEqual(recorded, [
            ("dungeon auto-join cost", "User says auto-join cost might not be 5000 coins", "game/dungeons.md"),
        ])


class TestResearcherAuditMode(_MemoryDBMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await self._setup_db()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.kb = KBStore(root / "kb")
        await self.kb.ensure_repo()
        __ = await self.kb.write_note(
            "game/dungeons.md",
            title="Dungeons",
            summary="Joining and rewards.",
            body="Auto-join costs 5000 coins.",
            sources=["ravenfall_legacy:DungeonManager.cs"],
            updated_by="researcher",
            commit_message="kb: add dungeons",
        )
        legacy = root / "legacy"
        __ = make_repo(legacy, {"DungeonManager.cs": "public const int AutoJoinCost = 5000;\n"})
        self.sandbox = SourceSandbox.from_paths(ravenfall_legacy=legacy)

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()
        await self._teardown_db()

    def _job(self, *, mode: str = "audit", issue: str | None = "Cost might be 10000") -> ResearchJob:
        ctx = AskContext("viewer", "1", "user", "abrokecube", "chan1", True)
        return ResearchJob(
            id="aud1",
            topic="dungeon auto-join cost",
            reason="knowledge audit",
            existing_note_path="game/dungeons.md",
            requesters=[Requester(ctx, "audit dungeons auto-join cost")],
            key="auto cost dungeon join",
            created=0.0,
            mode=mode,  # type: ignore[arg-type]
            suspected_issue=issue,
        )

    async def test_audit_confirms_accurate_note_without_rewriting(self) -> None:
        __ = await self.store.save(
            scope="chan1", kind="always", topic="Pirate mode", content="Talk like a pirate.", actor="mod1",
        )
        before_sha = await self.kb.head_sha()
        client = ScriptedClient([
            calls(("kb_read", {"path": "game/dungeons.md"}), ("src_read", {"repo": "ravenfall_legacy", "path": "DungeonManager.cs"})),
            text("Ahoy! Checked the code and the note is right — auto-join is still 5000 coins."),
            # Wrap-up turn sees note was accurate and replies without writing
            text("no changes needed"),
        ])
        researcher = CodeResearcher(client, "big", self.kb, self.sandbox, memory=self.store)
        answer = await researcher.run(self._job())
        self.assertIn("5000 coins", answer)
        self.assertEqual(await self.kb.head_sha(), before_sha)
        # Always-on style memory was passed to researcher
        sys_prompt = client.requests[0]["messages"][0]["content"]
        self.assertIn("Talk like a pirate.", sys_prompt)

    async def test_audit_fixes_inaccurate_note(self) -> None:
        __ = await self.kb.write_note(
            "game/dungeons.md",
            title="Dungeons",
            summary="Joining and rewards.",
            body="Auto-join costs 9999 coins.",
            sources=["ravenfall_legacy:DungeonManager.cs"],
            updated_by="researcher",
            commit_message="kb: wrong cost",
        )
        client = ScriptedClient([
            calls(("kb_read", {"path": "game/dungeons.md"}), ("src_read", {"repo": "ravenfall_legacy", "path": "DungeonManager.cs"})),
            calls(("kb_write_note", {
                "path": "game/dungeons.md",
                "title": "Dungeons",
                "summary": "Joining and rewards.",
                "body": "Auto-join costs 5000 coins.",
                "sources": ["ravenfall_legacy:DungeonManager.cs"],
                "commit_message": "kb(audit): fix auto-join cost to 5000",
            })),
            text("Good catch — my notes had 9999 coins, but the code shows 5000 coins. I've updated it."),
        ])
        researcher = CodeResearcher(client, "big", self.kb, self.sandbox)
        answer = await researcher.run(self._job())
        self.assertIn("updated it", answer)
        note = await self.kb.read_note("game/dungeons.md")
        self.assertIsNotNone(note)
        self.assertIn("5000 coins", note.body)

    async def test_queue_separates_research_and_audit_and_bypasses_cooldown(self) -> None:
        async def noop(_job: ResearchJob) -> str:
            return "ok"

        t = [100.0]
        queue = ResearchQueue(noop, user_cooldown_s=300, clock=lambda: t[0])
        ctx = AskContext("mod1", "1", "moderator", "abrokecube", "chan1", True, is_trusted=True)
        r1 = queue.submit("dungeons", "missing", "game/dungeons.md", Requester(ctx, "dungeons"))
        self.assertEqual(r1.status, "queued")
        # Same user, bypass_user_cooldown=True, mode="audit" -> not deduped against research & not cooled down
        r2 = queue.submit(
            "dungeons", "audit", "game/dungeons.md", Requester(ctx, "!aiaudit dungeons"),
            mode="audit", suspected_issue="wrong cost", bypass_user_cooldown=True,
        )
        self.assertEqual(r2.status, "queued")
        self.assertNotEqual(r1.job_id, r2.job_id)
        # Duplicate audit joins r2
        r3 = queue.submit(
            "dungeons", "audit", "game/dungeons.md", Requester(ctx, "audit dungeons"),
            mode="audit", suspected_issue="check again",
        )
        self.assertEqual(r3.status, "already_in_progress")
        self.assertEqual(r3.job_id, r2.job_id)


if __name__ == "__main__":
    unittest.main()
