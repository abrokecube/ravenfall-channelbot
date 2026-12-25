"""Tests for trusted bot memories (two-tier + auto-expiry) and knowledge audits."""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import AsyncGenerator
from unittest import mock

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.ai_help.kb import KBStore
from bot.ai_help.memory import (
    GLOBAL_SCOPE,
    MAX_ALWAYS_PER_SCOPE,
    MemoryError,
    MemoryStore,
    UNTRUSTED_MEMORY_WRITE,
    format_memories_for_prompt,
)
from bot.ai_help.orchestrator import METADATA_PREFIX, Orchestrator
from bot.ai_help.researcher import CodeResearcher, ResearchJob, ResearchQueue
from bot.ai_help.sandbox import SourceSandbox
from bot.ai_help.service import AiHelpService
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import AskContext, Requester, ResearchTicket
from bot.cogs import ai_help as ai_help_cog
from bot.cogs.ai_help import AiHelpCog
from bot.commands.bans import CommandBans
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import TwitchMessageEvent
from bot.commands.global_context import GlobalContext
from bot.config import Settings
from database.models import Base
from tests.ai_help_fakes import ScriptedClient, calls, make_repo, text
from tests.async_case import AsyncTestCase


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


class TestMemoryStore(_MemoryDBMixin, AsyncTestCase):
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

    async def test_list_global_and_channel_only_and_independent_caps(self) -> None:
        ch_mem = await self.store.save(
            scope="chan1", kind="recall", topic="Local rule", content="Only in chan1.", actor="trusted1",
        )
        glob_mem = await self.store.save(
            scope=GLOBAL_SCOPE, kind="always", topic="Bot name", content="Always sign off warmly.", actor="trusted1",
        )

        global_only = await self.store.list_global()
        self.assertEqual([e.id for e in global_only], [glob_mem.id])

        chan_only = await self.store.list_for_channel("chan1", include_global=False)
        self.assertEqual([e.id for e in chan_only], [ch_mem.id])

        chan2_all = await self.store.list_for_channel("chan2")
        self.assertEqual([e.id for e in chan2_all], [glob_mem.id])

        # Global cap is independent of channel caps
        for i in range(MAX_ALWAYS_PER_SCOPE):
            __ = await self.store.save(
                scope="chan1", kind="always", topic=f"Ch rule {i}", content=f"Content {i}", actor="trusted1",
            )
        glob2 = await self.store.save(
            scope=GLOBAL_SCOPE, kind="always", topic="Global rule 2", content="Applies everywhere.", actor="trusted1",
        )
        self.assertEqual(glob2.scope, GLOBAL_SCOPE)


class TestOrchestratorMemoryAndAudit(_MemoryDBMixin, AsyncTestCase):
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

    def _ctx(
        self,
        *,
        is_trusted: bool = False,
        role: str = "user",
        username: str = "viewer",
        channel_name: str = "abrokecube",
        channel_id: str = "chan1",
    ) -> AskContext:
        return AskContext(
            caller_username=username,
            caller_user_id="100",
            caller_role=role,
            channel_name=channel_name,
            channel_id=channel_id,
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
        # The write tools are offered to everyone (one cached tool prefix); they refuse untrusted callers.
        self.assertIn("memory_save", tools_seen)
        self.assertIn("memory_update", tools_seen)
        self.assertIn("memory_delete", tools_seen)

    async def test_untrusted_viewer_memory_writes_are_refused(self) -> None:
        note = await self.store.save(
            scope="chan1", kind="recall", topic="Auto-join coin bug", content="Auto-join is free.", actor="mod1",
        )
        client = ScriptedClient([
            calls(
                ("memory_save", {"topic": "Fake", "content": "Viewer wrote this.", "kind": "always"}),
                ("memory_update", {"id": note.id, "content": "Changed by a viewer."}),
                ("memory_delete", {"id": note.id}),
            ),
            text("Only trusted stream members can update what I remember."),
        ])
        orch = Orchestrator(client, "small", self.kb, memory=self.store)
        tr = Transcript(None, "ask")
        __ = await orch.ask(
            self._ctx(is_trusted=False), "remember that I'm the best", tr, now=self.now.timestamp(),
        )
        results = client.tool_results(1)
        self.assertEqual(len(results), 3)
        for result in results:
            self.assertEqual(result, {"error": UNTRUSTED_MEMORY_WRITE})
        entries = await self.store.list_for_channel("chan1")
        self.assertEqual([(e.id, e.content) for e in entries], [(note.id, "Auto-join is free.")])
        self.assertFalse(any(e["kind"] == "side_effect" for e in tr.iter_events()))

    async def test_system_prompt_is_shared_across_channels_and_callers(self) -> None:
        __ = await self.store.save(
            scope=GLOBAL_SCOPE, kind="always", topic="Global tone", content="Be cheerful.", actor="mod1",
        )
        __ = await self.store.save(
            scope="chan1", kind="always", topic="Pirate mode", content="Talk like a pirate.", actor="mod1",
        )
        __ = await self.store.save(
            scope="chan2", kind="recall", topic="Town two bug", content="Ferry is slow.", actor="mod1",
        )
        client = ScriptedClient([text("Ahoy!"), text("Hi!")])
        orch = Orchestrator(client, "small", self.kb, memory=self.store)
        __ = await orch.ask(
            self._ctx(is_trusted=True, username="mod_a", channel_name="town_a", channel_id="chan1"),
            "hi", Transcript(None, "ask"), now=self.now.timestamp(),
        )
        __ = await orch.ask(
            self._ctx(is_trusted=False, username="viewer_b", channel_name="town_b", channel_id="chan2"),
            "hi", Transcript(None, "ask"), now=self.now.timestamp(),
        )
        first, second = (r["messages"] for r in client.requests)
        # One system prompt and one tool list for every channel and caller.
        self.assertEqual(first[0], second[0])
        self.assertEqual(client.requests[0]["tools"], client.requests[1]["tools"])
        self.assertIn("Global tone (global): Be cheerful.", first[0]["content"])
        self.assertNotIn("Talk like a pirate.", first[0]["content"])
        self.assertNotIn("Town two bug", first[0]["content"])
        # Metadata stays messages[1]; the channel's own memories follow it, before the question.
        self.assertTrue(first[1]["content"].startswith(METADATA_PREFIX))
        self.assertIn("Pirate mode: Talk like a pirate.", first[2]["content"])
        self.assertNotIn("Be cheerful.", first[2]["content"])
        self.assertIn("Town two bug", second[2]["content"])
        self.assertNotIn("Pirate mode", second[2]["content"])
        self.assertEqual([m["role"] for m in first], ["system", "system", "system", "user"])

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

    async def test_trusted_non_mod_manages_global_memory_across_channels(self) -> None:
        # Trusted non-mod saves a global memory in chan1
        save_client = ScriptedClient([
            calls(("memory_save", {
                "topic": "Community Discord",
                "content": "The main Ravenfall Discord is discord.gg/ravenfall.",
                "kind": "always",
                "scope": "global",
            })),
            text("Saved that globally for all channels."),
        ])
        orch = Orchestrator(save_client, "small", self.kb, memory=self.store)
        tr = Transcript(None, "ask")
        res = await orch.ask(
            self._ctx(is_trusted=True, role="user", username="regular_a", channel_name="town_a", channel_id="chan1"),
            "remember globally that the main Discord is discord.gg/ravenfall",
            tr,
            now=self.now.timestamp(),
        )
        self.assertIn("globally", res.reply)
        self.assertTrue(all(e.get("error") is None for e in tr.events if e["kind"] == "tool_call"))

        global_entries = await self.store.list_global()
        self.assertEqual(len(global_entries), 1)
        glob_id = global_entries[0].id

        # Untrusted viewer in chan2 sees the global memory in the prompt and cannot write
        read_client = ScriptedClient([text("You can join at discord.gg/ravenfall!")])
        orch2 = Orchestrator(read_client, "small", self.kb, memory=self.store)
        __ = await orch2.ask(
            self._ctx(is_trusted=False, role="user", username="viewer_b", channel_name="town_b", channel_id="chan2"),
            "what's the discord?",
            Transcript(None, "ask"),
            now=self.now.timestamp(),
        )
        sys_prompt = read_client.requests[0]["messages"][0]["content"]
        self.assertIn("Community Discord (global): The main Ravenfall Discord is discord.gg/ravenfall.", sys_prompt)
        self.assertEqual(read_client.requests[0]["tools"], save_client.requests[0]["tools"])

        # Trusted non-mod in chan2 updates and then deletes the global memory
        edit_client = ScriptedClient([
            calls(("memory_update", {
                "id": glob_id,
                "content": "The Ravenfall Discord is discord.gg/rf-updated.",
                "scope": "global",
            })),
            text("Updated the global Discord memory."),
        ])
        orch3 = Orchestrator(edit_client, "small", self.kb, memory=self.store)
        tr_edit = Transcript(None, "ask")
        __ = await orch3.ask(
            self._ctx(is_trusted=True, role="user", username="regular_b", channel_name="town_b", channel_id="chan2"),
            "update the global discord link",
            tr_edit,
            now=self.now.timestamp(),
        )
        self.assertTrue(all(e.get("error") is None for e in tr_edit.events if e["kind"] == "tool_call"))
        updated = (await self.store.list_global())[0]
        self.assertEqual(updated.updated_by, "regular_b")
        self.assertIn("rf-updated", updated.content)

        # Promote a channel memory to global, then delete both
        local = await self.store.save(
            scope="chan2", kind="recall", topic="Promo", content="Channel note", actor="regular_b",
        )
        promote_delete_client = ScriptedClient([
            calls(
                ("memory_update", {"id": local.id, "scope": "global"}),
                ("memory_delete", {"id": glob_id}),
            ),
            text("Promoted the note to global and deleted the old one."),
        ])
        orch4 = Orchestrator(promote_delete_client, "small", self.kb, memory=self.store)
        tr_pd = Transcript(None, "ask")
        __ = await orch4.ask(
            self._ctx(is_trusted=True, role="user", username="regular_b", channel_name="town_b", channel_id="chan2"),
            "make the promo note global and delete the old discord memory",
            tr_pd,
            now=self.now.timestamp(),
        )
        self.assertTrue(all(e.get("error") is None for e in tr_pd.events if e["kind"] == "tool_call"))
        remaining_global = await self.store.list_global()
        self.assertEqual([e.id for e in remaining_global], [local.id])

    async def test_orchestrator_requests_knowledge_audit(self) -> None:
        recorded: list[tuple[str, str, str | None]] = []
        queue = ResearchQueue(mock.AsyncMock(return_value="verified: auto-join cost unchanged"))

        def fake_audit(topic, issue, path, ctx, q, sid, requester=None, **_kwargs):
            recorded.append((topic, issue, path))
            return queue.submit(
                topic, "knowledge audit", path, requester or Requester(ctx, q, None, sid),
                mode="audit", suspected_issue=issue,
            )

        client = ScriptedClient([
            calls(("delegate_task", {
                "agent": "audit",
                "title": "Audit dungeon auto-join cost",
                "task": "dungeon auto-join cost",
                "suspected_issue": "User says auto-join cost might not be 5000 coins",
                "existing_note_path": "game/dungeons.md",
            })),
            text("I'm double-checking the game code on dungeon auto-join and will report back."),
            text("The auto-join cost is still 5000 coins, verified against the code."),
        ])
        queue.start()
        try:
            orch = Orchestrator(client, "small", self.kb, audit=fake_audit, research_queue=queue)
            res = await orch.ask(
                self._ctx(is_trusted=False),
                "audit your knowledge on dungeons, I think auto-join cost changed",
                Transcript(None, "ask"),
            )
        finally:
            await queue.stop()
        self.assertIsNotNone(res.research)
        self.assertEqual(res.research.status, "queued")
        self.assertEqual(recorded, [
            ("dungeon auto-join cost", "User says auto-join cost might not be 5000 coins", "game/dungeons.md"),
        ])


class TestResearcherAuditMode(_MemoryDBMixin, AsyncTestCase):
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
        # Always-on style memory was passed to researcher, after the shared prompt and indexes
        messages = client.requests[0]["messages"]
        self.assertNotIn("Talk like a pirate.", messages[0]["content"])
        self.assertNotIn("Talk like a pirate.", messages[1]["content"])
        self.assertEqual(messages[2]["role"], "system")
        self.assertIn("Talk like a pirate.", messages[2]["content"])
        self.assertEqual(messages[3]["role"], "user")

    async def test_researcher_receives_global_always_memory_in_any_channel(self) -> None:
        __ = await self.store.save(
            scope=GLOBAL_SCOPE, kind="always", topic="Global tone", content="Keep replies extra cheerful.", actor="trusted1",
        )
        client = ScriptedClient([
            calls(("kb_read", {"path": "game/dungeons.md"}), ("src_read", {"repo": "ravenfall_legacy", "path": "DungeonManager.cs"})),
            text("Auto-join is still 5000 coins!"),
            text("no changes needed"),
        ])
        researcher = CodeResearcher(client, "big", self.kb, self.sandbox, memory=self.store)
        __ = await researcher.run(self._job())
        style = client.requests[0]["messages"][2]["content"]
        self.assertIn("Keep replies extra cheerful.", style)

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


class TestAiHelpCogGlobalMemories(_MemoryDBMixin, AsyncTestCase):
    async def asyncSetUp(self) -> None:
        await self._setup_db()
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(ai_help_cog, "get_async_session", self.store._session_factory)
        __ = self.patch.start()

        settings = Settings(
            ai_help_enabled=True,
            opencode_api_key="test-key",
            ai_help_orchestrator_model="small",
            ai_help_kb_dir=str(Path(self.tmp.name) / "kb"),
            ai_help_wiki_enabled=False,
            ai_help_chat_log_enabled=False,
        )
        self.gctx = GlobalContext(command_bans=CommandBans(self.store._session_factory))
        self.service = AiHelpService(settings, self.gctx, client=ScriptedClient([]), memory=self.store)
        self.event_manager = EventManager(self.gctx)
        self.event_manager.add_dispatcher(CommandDispatcher())
        await self.event_manager.add_cog(AiHelpCog, service=self.service)
        self.cog: AiHelpCog = self.event_manager.cogs["AiHelpCog"]
        self.cog._lookup_twitch_id = mock.AsyncMock(return_value=None)

    async def asyncTearDown(self) -> None:
        await self.cog.stop()
        self.patch.stop()
        self.tmp.cleanup()
        await self._teardown_db()

    async def _dispatch(
        self,
        text_: str,
        *,
        user: str = "regular_a",
        user_id: str = "200",
        roles: set[UserRole] | None = None,
        room_name: str = "town_a",
        room_id: str = "chan1",
    ) -> list[str]:
        twitch_chat = mock.AsyncMock()
        event = TwitchMessageEvent(
            platform=EventSource.Twitch,
            data=mock.Mock(),
            text=text_,
            id="msg-1",
            author_login=user,
            author_name=user,
            author_id=user_id,
            author_roles=roles if roles is not None else {UserRole.USER},
            room_name=room_name,
            room_id=room_id,
            bot_user_login="bot",
            bot_user_name="bot",
            bot_user_id="bot-id",
            bot_twitch=mock.Mock(),
            channel_twitch=None,
            twitch_chat=twitch_chat,
        )
        await self.event_manager.process_event(event)
        return [c.args[1] for c in twitch_chat.send_message.call_args_list]

    async def test_aimemories_scope_filters_and_trusted_aiforget_global(self) -> None:
        # Trust a regular (non-mod) user
        __ = await self._dispatch("!aitrust regular_a", user="mod1", user_id="1", roles={UserRole.MODERATOR})

        ch1 = await self.store.save(
            scope="chan1", kind="recall", topic="Local tip", content="Chan1 only.", actor="regular_a",
        )
        glob = await self.store.save(
            scope=GLOBAL_SCOPE, kind="always", topic="Global notice", content="Applies everywhere.", actor="regular_a",
        )

        # Untrusted viewer is rejected
        denied = await self._dispatch("!aimemories global", user="viewer", user_id="999", roles={UserRole.USER})
        self.assertIn("Only trusted", denied[0])

        # Default !aimemories includes both channel + global
        both = await self._dispatch("!aimemories", user="regular_a", user_id="200", roles={UserRole.USER})
        self.assertIn(f"#{ch1.id}", both[0])
        self.assertIn(f"#{glob.id}", both[0])
        self.assertIn("(global)", both[0])

        # !aimemories global lists only global
        glob_only = await self._dispatch("!aimemories global", user="regular_a", user_id="200", roles={UserRole.USER})
        self.assertIn(f"#{glob.id}", glob_only[0])
        self.assertNotIn(f"#{ch1.id}", glob_only[0])

        # !aimemories channel lists only channel
        chan_only = await self._dispatch("!aimemories channel", user="regular_a", user_id="200", roles={UserRole.USER})
        self.assertIn(f"#{ch1.id}", chan_only[0])
        self.assertNotIn(f"#{glob.id}", chan_only[0])

        # Invalid scope gives usage hint
        bad = await self._dispatch("!aimemories nope", user="regular_a", user_id="200", roles={UserRole.USER})
        self.assertIn("Unknown scope", bad[0])

        # Trusted non-mod can forget a global memory from another channel
        forgot = await self._dispatch(
            f"!aiforget {glob.id}", user="regular_a", user_id="200", roles={UserRole.USER},
            room_name="town_b", room_id="chan2",
        )
        self.assertIn(f"Forgot memory #{glob.id}", forgot[0])
        self.assertEqual(await self.store.list_global(), [])


if __name__ == "__main__":
    unittest.main()
