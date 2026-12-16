"""Tests for T3-style subagent delegation (`bot/ai_help/subagents.py`).

Run with: uv run python -m unittest tests.test_ai_help_subagents

Covers the four delegation tools through the Orchestrator and the manager
directly: async/wait delegation, steering and resume, cancellation with
document rollback, researcher admission control, interim acks and
`waiting_for_children` parking, cross-loop wakeup from the research queue,
deduped multi-user wakeup, crashed-parent fallback, and KV-cache stability.
"""

from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from bot.ai_help.chat_transcript import SESSIONS_HINT
from bot.ai_help.client import ToolError
from bot.ai_help.document import DraftDocument
from bot.ai_help.kb import KBStore, dump_note
from bot.ai_help.orchestrator import FALLBACK_RESEARCH_UPDATE, FALLBACK_UPDATE, Orchestrator
from bot.ai_help.researcher import CodeResearcher, ResearchJob, ResearchQueue, ResearchSubscriber
from bot.ai_help.sandbox import SourceSandbox
from bot.ai_help.subagents import (
    MAX_FOLLOW_UPS_PER_CHILD,
    TITLE_FROM_TASK_CHARS,
    SubagentManager,
    SubagentRecord,
    format_completion_notice,
    make_subagent_tools,
    title_from_task,
)
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import ActiveSessionSummary, AskContext, AskSession, Requester, ResearchTicket
from tests.ai_help_fakes import ScriptedClient, calls, text
from tests.async_case import AsyncTestCase


def _ctx(user: str = "alice", user_id: str = "1001", channel: str = "town1", cid: str = "100") -> AskContext:
    return AskContext(
        caller_username=user,
        caller_user_id=user_id,
        caller_role="user",
        channel_name=channel,
        channel_id=cid,
        is_managed_town=True,
        message_id=f"msg-{user}",
    )


CTX = _ctx()


def _write_note(root: Path, rel: str, title: str, summary: str, body: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    __ = target.write_text(dump_note({"title": title, "summary": summary}, body), encoding="utf-8")


class StubDataAgent:
    """A configurable DataAgent stand-in with the new conversation API."""

    def __init__(self, *, blocker: asyncio.Event | None = None, answer: str = "Mining is 82."):
        self.blocker = blocker
        self.answer = answer
        self.conversations: list[list[dict[str, Any]]] = []
        self.drained: list[list[str]] = []
        self.cancelled = False

    def build_initial_messages(self, question, ctx, *, town=None, target_user=None, document=None):
        return [
            {"role": "system", "content": "data system"},
            {"role": "user", "content": question},
        ]

    async def run_conversation(self, messages, ctx, *, transcript=None, session_id=None,
                               document=None, edit_token=None, drain_steer=None, max_steps=5):
        self.conversations.append(list(messages))
        try:
            if self.blocker is not None:
                await self.blocker.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if drain_steer is not None:
            steers = drain_steer()
            if steers:
                self.drained.append(steers)
        return self.answer


class OrchestratorBase(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.kb_root = Path(self.tmp.name) / "kb"
        self.kb_root.mkdir()
        _write_note(self.kb_root, "game/dungeons.md", "Dungeon Loot", "Loot rolls", "Each boss rolls 3x.")
        self.kb = KBStore(self.kb_root)
        (self.kb_root / "INDEX.md").write_text(
            KBStore.build_index(self.kb.list_notes_sync()), encoding="utf-8",
        )

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()


class DelegateTaskTests(OrchestratorBase):
    async def test_delegate_data_wait_returns_summary_inline(self) -> None:
        transcript = Transcript(None, "ask")
        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "My mining level",
                                     "task": "What is my mining level?", "mode": "wait"})),
            text("Your Mining is 82."),
        ])
        orch = Orchestrator(client, "small", self.kb, data_agent=StubDataAgent())
        result = await orch.ask(CTX, "what is my mining level?", transcript)
        self.assertEqual(result.reply, "Your Mining is 82.")
        delegated = client.tool_results(1)[0]
        self.assertEqual(delegated["status"], "completed")
        self.assertEqual(delegated["summary"], "Mining is 82.")
        self.assertEqual(delegated["task_id"], "t1")
        # No live children remained, so the loop finished without parking.
        self.assertNotIn("waiting_for_children", [e["kind"] for e in transcript.events])

    async def test_delegate_data_wait_timeout_keeps_child_running_then_wakes(self) -> None:
        blocker = asyncio.Event()
        agent = StubDataAgent(blocker=blocker)

        async def release_later() -> None:
            await asyncio.sleep(0.1)
            blocker.set()

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "Slow lookup", "task": "slow lookup",
                                     "mode": "wait", "timeout_s": 0.02})),
            text("Still gathering it, hang tight."),
            text("Your Mining is 82."),
        ])
        releaser = asyncio.create_task(release_later())
        try:
            orch = Orchestrator(client, "small", self.kb, data_agent=agent)
            result = await orch.ask(CTX, "slow question", Transcript(None, "ask"))
        finally:
            await releaser
        self.assertFalse(agent.cancelled, "timeout must not cancel the child")
        timed_out = client.tool_results(1)[0]
        self.assertEqual(timed_out["status"], "running")
        self.assertEqual(timed_out["interrupted_by"], "timeout")
        self.assertIn("NOT cancelled", timed_out["message"])
        # The turn ended with the child live -> parked -> woken -> notice -> final answer.
        notice = client.requests[2]["messages"][-1]["content"]
        self.assertIn("[Subagent t1 (data", notice)
        self.assertIn("Mining is 82.", notice)
        self.assertEqual(result.reply, "Your Mining is 82.")

    async def test_child_finishing_during_the_parking_turn_still_answers(self) -> None:
        blocker = asyncio.Event()
        agent = StubDataAgent(blocker=blocker)

        async def park_while_it_finishes(_messages: list[dict]) -> object:
            # The wait timed out; the child finishes while the model writes its parking line.
            blocker.set()
            await asyncio.sleep(0.05)
            return text("Still checking, back in a moment.")

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "Slow lookup", "task": "slow lookup",
                                     "mode": "wait", "timeout_s": 0.02})),
            park_while_it_finishes,
            text("Your Mining is 82."),
        ])
        orch = Orchestrator(client, "small", self.kb, data_agent=agent)
        result = await orch.ask(CTX, "slow question", Transcript(None, "ask"))
        self.assertIn("[Subagent t1 (data", client.requests[2]["messages"][-1]["content"])
        self.assertEqual(result.reply, "Your Mining is 82.")

    async def test_large_first_turn_allotment_leaves_room_for_a_backgrounded_lookup(self) -> None:
        # 781aaa277008: live ran max_steps=999, steps_per_wake=5 (total raised to
        # 1004). The first turn was charged all 999 though it parked after 4 steps,
        # one wake spent the rest, and a later timed-out wait's data child was
        # cancelled at the end of the ask: the chatter got "back in a moment".
        blocker = asyncio.Event()

        class SecondLookupBlocks(StubDataAgent):
            async def run_conversation(self, messages, ctx, **kwargs):
                self.conversations.append(list(messages))
                if len(self.conversations) == 1:
                    return "Version 0.9.8.4."
                try:
                    await blocker.wait()
                except asyncio.CancelledError:
                    self.cancelled = True
                    raise
                return "No Great Strength Potion on any character."

        agent = SecondLookupBlocks()

        async def release_later() -> None:
            await asyncio.sleep(0.1)
            blocker.set()

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "Version", "task": "game version",
                                     "mode": "async"})),
            text("Checking the version."),
            calls(("delegate_task", {"agent": "data", "title": "Potions", "task": "potion counts",
                                     "mode": "wait", "timeout_s": 0.02})),
            text("Double-checking your potions, back in a moment."),
            text("You have no Great Strength Potion, so nothing was queued."),
        ])
        releaser = asyncio.create_task(release_later())
        try:
            orch = Orchestrator(
                client, "small", self.kb, data_agent=agent, max_steps=999, steps_per_wake=5, max_total_steps=999,
            )
            result = await asyncio.wait_for(orch.ask(CTX, "auto use", Transcript(None, "ask")), timeout=10)
        finally:
            await releaser
        self.assertFalse(agent.cancelled, "the backgrounded lookup must not be cancelled")
        self.assertIn("No Great Strength Potion", client.requests[4]["messages"][-1]["content"])
        self.assertEqual(result.reply, "You have no Great Strength Potion, so nothing was queued.")

    async def test_exhausted_budget_still_parks_on_a_backgrounded_data_child(self) -> None:
        blocker = asyncio.Event()
        agent = StubDataAgent(blocker=blocker)

        async def release_later() -> None:
            await asyncio.sleep(0.1)
            blocker.set()

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "Slow lookup", "task": "slow lookup",
                                     "mode": "wait", "timeout_s": 0.02})),
            text("Still gathering it, hang tight."),
            text("Your Mining is 82."),
        ])
        releaser = asyncio.create_task(release_later())
        transcript = Transcript(None, "ask")
        try:
            orch = Orchestrator(client, "small", self.kb, data_agent=agent, max_steps=1, steps_per_wake=1)
            orch.max_total_steps = 1
            result = await asyncio.wait_for(orch.ask(CTX, "slow question", transcript), timeout=10)
        finally:
            await releaser
        self.assertFalse(agent.cancelled, "a spent budget must not cancel the child")
        self.assertIn("waiting_for_children", [e["kind"] for e in transcript.events])
        self.assertEqual(result.reply, "Your Mining is 82.")

    async def test_parallel_data_fanout_wakes_with_both_results(self) -> None:
        release = asyncio.Event()

        class TwoPhaseAgent(StubDataAgent):
            def __init__(self) -> None:
                super().__init__()
                self.finished = 0

            async def run_conversation(self, messages, ctx, **kwargs):
                await release.wait()
                self.finished += 1
                return f"fact {self.finished}"

        agent = TwoPhaseAgent()

        async def release_soon() -> None:
            await asyncio.sleep(0.05)
            release.set()

        client = ScriptedClient([
            calls(
                ("delegate_task", {"agent": "data", "title": "Mining level", "task": "my mining level"}),
                ("delegate_task", {"agent": "data", "title": "Town boost", "task": "boost in town1",
                                   "town": "town1"}),
            ),
            text("Gathering your stats and the town boost."),
            text("Your Mining is 82 and the town has a Woodcutting boost."),
        ])
        releaser = asyncio.create_task(release_soon())
        try:
            orch = Orchestrator(client, "small", self.kb, data_agent=agent)
            result = await orch.ask(CTX, "my mining level and the town boost?", Transcript(None, "ask"))
        finally:
            await releaser
        self.assertEqual(agent.finished, 2, "both children ran concurrently")
        notice = client.requests[2]["messages"][-1]["content"]
        self.assertIn("fact 1", notice)
        self.assertIn("fact 2", notice)
        self.assertEqual(result.reply, "Your Mining is 82 and the town has a Woodcutting boost.")
        # KV-cache stability across the delegation turns.
        self.assertEqual(client.requests[1]["tools"], client.requests[0]["tools"])
        self.assertEqual(client.requests[2]["tools"], client.requests[0]["tools"])
        self.assertEqual(client.requests[0]["messages"][0], client.requests[2]["messages"][0])

    async def test_delegate_researcher_denied_admission_shapes_preserved(self) -> None:
        transcript = Transcript(None, "ask")

        def research(*_args, **_kwargs):
            return ResearchTicket("budget_exhausted", retry_after_s=3600)

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "researcher", "title": "Sailing exp",
                                     "task": "sailing exp formula"})),
            text("I can't check the code right now, but from my notes sailing levels up by sailing."),
        ])
        orch = Orchestrator(client, "small", self.kb, research=research)
        result = await orch.ask(CTX, "sailing exp?", transcript)
        denied = client.tool_results(1)[0]
        self.assertEqual(denied["status"], "budget_exhausted")
        self.assertFalse(denied["queued"])
        self.assertIn("NOT queued", denied["message"])
        self.assertEqual(result.research.status, "budget_exhausted")
        self.assertNotIn("waiting_for_children", [e["kind"] for e in transcript.events])

    async def test_delegate_researcher_wait_mode_recommends_async(self) -> None:
        queue = ResearchQueue(mock.AsyncMock(return_value="verified"))
        client = ScriptedClient([
            calls(("delegate_task", {"agent": "researcher", "title": "Sailing exp",
                                     "task": "sailing exp formula", "mode": "wait"})),
            text("Checking the code, I'll ping you shortly."),
            text("Sailing exp verified."),
        ])
        queue.start()
        try:
            orch = Orchestrator(
                client, "small", self.kb,
                research=lambda topic, reason, existing, ctx, question, parent, requester=None, **_kwargs: queue.submit(
                    topic, reason, existing, requester or Requester(ctx, question, None, parent),
                ),
                research_queue=queue,
            )
            result = await orch.ask(CTX, "sailing exp?", Transcript(None, "ask"))
        finally:
            await queue.stop()
        delegated = client.tool_results(1)[0]
        self.assertEqual(delegated["status"], "queued")
        self.assertIn("END YOUR TURN", delegated["note"])
        self.assertEqual(result.reply, "Sailing exp verified.")

    async def test_subagent_caps_are_enforced(self) -> None:
        release = asyncio.Event()
        agent = StubDataAgent(blocker=release)

        async def release_soon() -> None:
            await asyncio.sleep(0.05)
            release.set()

        client = ScriptedClient([
            calls(
                ("delegate_task", {"agent": "data", "title": "One", "task": "lookup one"}),
                ("delegate_task", {"agent": "data", "title": "Two", "task": "lookup two"}),
                ("delegate_task", {"agent": "data", "title": "Three", "task": "lookup three"}),
                ("delegate_task", {"agent": "data", "title": "Four", "task": "lookup four"}),
            ),
            text("Kicking off the lookups."),
            text("All three lookups came back fine."),
        ])
        releaser = asyncio.create_task(release_soon())
        try:
            orch = Orchestrator(client, "small", self.kb, data_agent=agent)
            result = await orch.ask(CTX, "fan out everything", Transcript(None, "ask"))
        finally:
            await releaser
        results = client.tool_results(1)
        self.assertEqual([r.get("status") for r in results[:3]], ["running", "running", "running"])
        self.assertIn("error", results[3])
        self.assertIn("Too many concurrent data lookups", results[3]["error"])
        self.assertEqual(result.reply, "All three lookups came back fine.")


class ManagerLevelTests(AsyncTestCase):
    """Manager-level behavior without the orchestrator loop."""

    def make_manager(self, *, data_agent=None, queue=None, ctx: AskContext = CTX,
                     send=None, session: AskSession | None = None) -> SubagentManager:
        def submit(topic, reason, existing, c, question, parent, requester=None, **_kwargs):
            assert queue is not None
            return queue.submit(topic, reason, existing, requester or Requester(c, question, send, parent))

        def cancel(job_id, c, reason):
            assert queue is not None
            return queue.cancel(job_id, caller_user_id=c.caller_user_id,
                                caller_username=c.caller_username, allow_any=False, reason=reason)

        return SubagentManager(
            ctx=ctx, question="the question", transcript=Transcript(None, "ask"),
            session_id="sess-1", session=session, data_agent=data_agent,
            submit_research=submit, submit_audit=submit, research_queue=queue,
            cancel_research=cancel, make_send=(lambda c: send) if send is not None else None,
        )

    async def test_task_message_steers_running_child_and_resumes_completed_child(self) -> None:
        agent = StubDataAgent()
        manager = self.make_manager(data_agent=agent)
        tools = {t.name: t for t in make_subagent_tools(manager)}
        __ = await tools["delegate_task"].handler(agent="data", title="Mining", task="my mining level", mode="wait")
        record = manager._records[0]
        self.assertEqual(record.state, "completed")
        self.assertEqual(len(agent.conversations), 1)

        # Steering a completed child resumes its saved conversation.
        first_messages = agent.conversations[0]
        first_session = record.session_id
        self.assertIsNone(record.transcript.header["resumed_from"])
        self.assertNotIn("resumed", [e["kind"] for e in record.transcript.events])
        resumed = await tools["task_message"].handler(task_id="t1", message="What about woodcutting?", mode="wait")
        self.assertEqual(resumed["status"], "completed")
        # The resumed run's own transcript says it's a resume and links the run it continues.
        child = record.transcript
        self.assertNotEqual(child.session_id, first_session)
        self.assertEqual(child.header["resumed_from"], first_session)
        self.assertEqual(child.header["follow_up"], 1)
        [event] = [e for e in child.events if e["kind"] == "resumed"]
        self.assertEqual(event["resumed_from"], first_session)
        self.assertEqual(event["earlier_runs"], 1)
        self.assertFalse(event["from_earlier_turn"])
        self.assertEqual([r["session_id"] for r in record.runs], [first_session, child.session_id])
        self.assertEqual(resumed["summary"], "Mining is 82.")
        self.assertEqual(record.follow_up_count, 1)
        self.assertEqual(agent.conversations[1][0], first_messages[0], "resume keeps the KV prefix")
        follow_up_msg = agent.conversations[1][-1]
        self.assertEqual(follow_up_msg["role"], "user")
        self.assertIn("What about woodcutting?", follow_up_msg["content"])
        self.assertIn(record.task, agent.conversations[1][1]["content"])

        # Two more follow-ups hit the cap.
        __ = await tools["task_message"].handler(task_id="t1", message="and fishing?", mode="wait")
        with self.assertRaises(ToolError):
            __ = await tools["task_message"].handler(task_id="t1", message="and cooking?", mode="wait")
        self.assertEqual(record.follow_up_count, MAX_FOLLOW_UPS_PER_CHILD)

    async def test_task_message_running_data_child_reads_inbox_on_next_step(self) -> None:
        blocker = asyncio.Event()
        agent = StubDataAgent(blocker=blocker)
        manager = self.make_manager(data_agent=agent)
        tools = {t.name: t for t in make_subagent_tools(manager)}
        __ = await tools["delegate_task"].handler(agent="data", title="Slow", task="slow lookup")
        steered = await tools["task_message"].handler(task_id="t1", message="narrow it to mining")
        self.assertEqual(steered, {
            "task_id": "t1", "status": "steered", "note": "The data lookup will read this on its next step.",
        })
        blocker.set()
        __ = await manager.wait_for_event()
        records = manager.drain_new_completions()
        self.assertEqual(records[0].summary, "Mining is 82.")
        self.assertEqual(agent.drained, [["narrow it to mining"]])

    async def test_task_message_wait_mode_on_running_child_steers_and_waits(self) -> None:
        blocker = asyncio.Event()
        agent = StubDataAgent(blocker=blocker)
        manager = self.make_manager(data_agent=agent)
        tools = {t.name: t for t in make_subagent_tools(manager)}
        __ = await tools["delegate_task"].handler(agent="data", title="Slow", task="slow lookup")

        async def release_soon() -> None:
            await asyncio.sleep(0.05)
            blocker.set()

        releaser = asyncio.create_task(release_soon())
        try:
            waited = await tools["task_message"].handler(
                task_id="t1", message="narrow it to mining", mode="wait", timeout_s=5.0,
            )
        finally:
            await releaser
        record = manager._records[0]
        self.assertEqual(waited["status"], "completed")
        self.assertEqual(waited["summary"], "Mining is 82.")
        self.assertEqual(record.state, "completed")
        self.assertTrue(record.delivered, "the inline wait delivered the result")
        self.assertEqual(agent.drained, [["narrow it to mining"]])

    async def test_task_wait_edge_cases(self) -> None:
        agent = StubDataAgent()
        manager = self.make_manager(data_agent=agent)
        tools = {t.name: t for t in make_subagent_tools(manager)}
        self.assertIn("task_wait", tools)
        __ = await tools["delegate_task"].handler(agent="data", title="Quick", task="quick lookup", mode="wait")
        record = manager._records[0]
        record.delivered = False
        completed = await tools["task_wait"].handler(task_id="t1")
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["summary"], "Mining is 82.")
        self.assertTrue(record.delivered, "task_wait marks a completed child delivered")

        class FailingAgent(StubDataAgent):
            async def run_conversation(self, messages, ctx, **kwargs):
                raise RuntimeError("boom")

        fail_manager = self.make_manager(data_agent=FailingAgent())
        fail_tools = {t.name: t for t in make_subagent_tools(fail_manager)}
        __ = await fail_tools["delegate_task"].handler(agent="data", title="Bad", task="bad lookup")
        for _ in range(200):
            if fail_manager._records[0].state == "failed":
                break
            await asyncio.sleep(0.01)
        failed = await fail_tools["task_wait"].handler(task_id="t1")
        self.assertEqual(failed["status"], "failed")
        self.assertIn("boom", failed["error"])

        blocker = asyncio.Event()
        cancel_manager = self.make_manager(data_agent=StubDataAgent(blocker=blocker))
        cancel_tools = {t.name: t for t in make_subagent_tools(cancel_manager)}
        __ = await cancel_tools["delegate_task"].handler(agent="data", title="Slow", task="slow lookup")
        __ = await cancel_tools["task_cancel"].handler(task_id="t1")
        cancelled = await cancel_tools["task_wait"].handler(task_id="t1")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIn("delegate_task", cancelled["note"])

        queue = ResearchQueue(mock.AsyncMock(return_value="verified"))
        research_manager = self.make_manager(queue=queue)
        research_tools = {t.name: t for t in make_subagent_tools(research_manager)}
        __ = await research_tools["delegate_task"].handler(agent="researcher", title="Sailing", task="sailing exp")
        queued = await research_tools["task_wait"].handler(task_id="t1")
        self.assertEqual(queued["status"], "queued")
        self.assertEqual(queued["agent"], "researcher")
        self.assertIn("END YOUR TURN", queued["note"])
        self.assertIn("research_job_id", queued)

        gate = asyncio.Event()

        async def gated_runner(job: ResearchJob) -> str:
            await gate.wait()
            return "verified"

        running_queue = ResearchQueue(gated_runner)
        running_manager = self.make_manager(queue=running_queue)
        running_tools = {t.name: t for t in make_subagent_tools(running_manager)}
        __ = await running_tools["delegate_task"].handler(agent="researcher", title="Sailing", task="sailing exp")
        running_queue.start()
        try:
            for _ in range(200):
                if running_manager._records[0].work_state(running_queue) == "running":
                    break
                await asyncio.sleep(0.01)
            running = await running_tools["task_wait"].handler(task_id="t1")
            self.assertEqual(running["status"], "running")
            self.assertIn("END YOUR TURN", running["note"])
        finally:
            gate.set()
            await running_queue.stop()

        with self.assertRaises(ToolError):
            __ = await tools["task_wait"].handler(task_id="nope")

    async def test_task_message_on_cancelled_child_raises(self) -> None:
        blocker = asyncio.Event()
        manager = self.make_manager(data_agent=StubDataAgent(blocker=blocker))
        tools = {t.name: t for t in make_subagent_tools(manager)}
        __ = await tools["delegate_task"].handler(agent="data", title="Slow", task="slow lookup")
        res = await tools["task_cancel"].handler(task_id="t1")
        self.assertTrue(res["cancelled"])
        with self.assertRaises(ToolError):
            __ = await tools["task_message"].handler(task_id="t1", message="hello?")
        blocker.set()
        await asyncio.sleep(0.01)

    async def test_task_cancel_sole_all_and_ambiguous(self) -> None:
        blocker = asyncio.Event()
        agent = StubDataAgent(blocker=blocker)
        manager = self.make_manager(data_agent=agent)
        tools = {t.name: t for t in make_subagent_tools(manager)}
        __ = await tools["delegate_task"].handler(agent="data", title="One", task="one")
        __ = await tools["delegate_task"].handler(agent="data", title="Two", task="two")

        ambiguous = await tools["task_cancel"].handler()
        self.assertEqual(ambiguous["status"], "ambiguous")
        self.assertEqual([t["task_id"] for t in ambiguous["tasks"]], ["t1", "t2"])

        sole = await tools["task_cancel"].handler(task_id="t1")
        self.assertTrue(sole["cancelled"])
        self.assertEqual(sole["cancelled_tasks"], ["t1"])

        everything = await tools["task_cancel"].handler(all=True)
        self.assertTrue(everything["cancelled"])
        self.assertEqual(everything["cancelled_tasks"], ["t2"])
        blocker.set()

    async def test_task_cancel_rolls_back_partial_document_edits(self) -> None:
        doc = DraftDocument()
        __ = doc.write("Base content", title="Base", agent="orchestrator")

        class DocWritingAgent(StubDataAgent):
            async def run_conversation(self, messages, ctx, *, transcript=None, session_id=None,
                                       document=None, edit_token=None, drain_steer=None, max_steps=5):
                __ = document.edit(old_text="Base content", new_text="Base content\n\nPartial stale table",
                                   agent="data", edit_token=edit_token)
                await asyncio.sleep(10)
                return "never"

        manager = self.make_manager(data_agent=DocWritingAgent())
        manager._doc = doc
        tools = {t.name: t for t in make_subagent_tools(manager)}
        __ = await tools["delegate_task"].handler(agent="data", title="Big table", task="big table")
        await asyncio.sleep(0.01)
        res = await tools["task_cancel"].handler(task_id="t1")
        self.assertTrue(res["cancelled"])
        self.assertEqual(doc.content, "Base content", "the child's partial edit was rolled back")
        await asyncio.sleep(0.01)

    async def test_task_message_queued_research_appends_extra_instructions(self) -> None:
        queue = ResearchQueue(mock.AsyncMock(return_value="verified"))
        manager = self.make_manager(queue=queue)
        tools = {t.name: t for t in make_subagent_tools(manager)}
        __ = await tools["delegate_task"].handler(agent="researcher", title="Sailing exp",
                                                  task="sailing exp formula")
        steered = await tools["task_message"].handler(task_id="t1", message="check rested exp too")
        self.assertEqual(steered["status"], "steered")
        job = queue.get_job(manager._records[0].research_job_id)
        assert job is not None
        self.assertEqual(job.extra_instructions, ["check rested exp too"])

        # Another viewer's deduped requester can't change the brief.
        bob_manager = self.make_manager(queue=queue, ctx=_ctx("bob", "2002"))
        __ = await bob_manager.delegate(agent="researcher", title="Sailing exp", task="the sailing exp formula!")
        bob_record = bob_manager._records[0]
        with self.assertRaises(ToolError):
            __ = await bob_manager.message(bob_record.task_id, "make it about sailing instead")

    async def test_research_job_knows_its_parent_before_a_worker_can_start_it(self) -> None:
        queue = ResearchQueue(mock.AsyncMock(return_value="verified"), user_cooldown_s=300)
        picked: list[tuple[str | None, list[str | None]]] = []

        def submit(topic, reason, existing, c, question, parent, requester=None, **_kwargs):
            ticket = queue.submit(topic, reason, existing, requester)
            # An idle worker on the queue's own loop takes the job before submit() even returns.
            job = queue._next()
            if job is not None:
                picked.append((job.parent_task_id, [s.task_id for s in job.subscribers]))
            return ticket

        manager = SubagentManager(
            ctx=CTX, question="the question", transcript=Transcript(None, "ask"),
            session_id="sess-1", submit_research=submit, submit_audit=submit, research_queue=queue,
        )
        res = await manager.delegate(agent="researcher", title="Sailing exp", task="sailing exp formula")
        self.assertEqual(picked, [("t1", ["t1"])])
        self.assertEqual(manager._records[0].state, "running")
        job = queue.get_job(res["research_job_id"])
        assert job is not None
        self.assertEqual(manager._records[0].session_id, job.session_id)

        # A refused job leaves no child behind, and its task id goes to the next one.
        refused = await manager.delegate(agent="researcher", title="Mining exp", task="ore mining speed")
        self.assertEqual(refused["status"], "cooldown")
        self.assertEqual([r.task_id for r in manager._records], ["t1"])
        self.assertEqual(manager._new_record("data", "Next", "next").task_id, "t2")

    async def test_delegate_researcher_forwards_town_and_target_user(self) -> None:
        queue = ResearchQueue(mock.AsyncMock(return_value="verified"))
        seen: dict[str, Any] = {}

        def submit(topic, reason, existing, c, question, parent, requester=None,
                   town=None, target_user=None, **_kwargs):
            seen.update(topic=topic, town=town, target_user=target_user)
            return queue.submit(
                topic, reason, existing, requester or Requester(c, question, None, parent),
                town=town, target_user=target_user,
            )

        manager = SubagentManager(
            ctx=CTX, question="the question", transcript=Transcript(None, "ask"),
            session_id="sess-1", submit_research=submit, submit_audit=submit, research_queue=queue,
        )
        res = await manager.delegate(
            agent="researcher", title="Bob cooldowns", task="check bob's attack cooldowns",
            town="town1", target_user="bob",
        )
        self.assertEqual(res["status"], "queued")
        self.assertEqual(seen, {"topic": "check bob's attack cooldowns", "town": "town1", "target_user": "bob"})
        record = manager._records[0]
        self.assertEqual((record.town, record.target_user), ("town1", "bob"))
        job = queue.get_job(res["research_job_id"])
        assert job is not None
        self.assertEqual(job.town, "town1")
        self.assertEqual(job.target_user, "bob")
        self.assertTrue(job.personalized)

        # A different caller's personalized duplicate is NOT merged onto that job.
        bob_manager = SubagentManager(
            ctx=_ctx("bob", "2002"), question="bob question", transcript=Transcript(None, "ask"),
            session_id="sess-bob", submit_research=submit, submit_audit=submit, research_queue=queue,
        )
        res2 = await bob_manager.delegate(
            agent="researcher", title="Bob cooldowns", task="check bob's attack cooldowns",
            target_user="bob",
        )
        self.assertEqual(res2["status"], "queued")
        self.assertNotEqual(res2["research_job_id"], res["research_job_id"])

    async def test_task_status_marks_delivered_and_lists_children(self) -> None:
        queue = ResearchQueue(mock.AsyncMock(return_value="verified"))
        manager = self.make_manager(queue=queue, data_agent=StubDataAgent())
        tools = {t.name: t for t in make_subagent_tools(manager)}
        __ = await tools["delegate_task"].handler(agent="data", title="Quick", task="quick lookup", mode="wait")
        __ = await tools["delegate_task"].handler(agent="researcher", title="Sailing", task="sailing exp")

        listing = await tools["task_status"].handler()
        self.assertEqual(listing["count"], 2)
        self.assertEqual([c["task_id"] for c in listing["children"]], ["t1", "t2"])
        self.assertEqual([c["work_state"] for c in listing["children"]], ["completed", "queued"])
        self.assertIn("Never poll", listing["note"])

        one = await tools["task_status"].handler(task_id="t1")
        self.assertEqual(one["summary"], "Mining is 82.")
        self.assertEqual(manager._records[0].delivered, True)
        with self.assertRaises(ToolError):
            __ = await tools["task_status"].handler(task_id="nope")

    async def test_resumed_data_child_keeps_every_run_in_digest(self) -> None:
        agent = StubDataAgent()
        manager = self.make_manager(data_agent=agent)
        __ = await manager.delegate(agent="data", title="Mining", task="my mining level", mode="wait",
                                    town="town1", target_user="alice")
        agent.answer = "Woodcutting is 70."
        __ = await manager.message("t1", "What about woodcutting?", mode="wait")
        record = manager._records[0]
        self.assertEqual(record.summary, "Woodcutting is 70.", "summary stays the latest answer")

        entry = manager.digest_entries()[0]
        self.assertEqual(entry["summary"], "Woodcutting is 70.")
        self.assertEqual(entry["task"], "my mining level")
        self.assertEqual((entry["town"], entry["target_user"]), ("town1", "alice"))
        self.assertEqual(entry["child_session_id"], record.session_id)
        runs = entry["runs"]
        self.assertEqual([r["question"] for r in runs], ["my mining level", "What about woodcutting?"])
        self.assertEqual([r["answer"] for r in runs], ["Mining is 82.", "Woodcutting is 70."])
        self.assertEqual([r["state"] for r in runs], ["completed", "completed"])
        self.assertEqual(entry["finished_at"], runs[-1]["finished_at"])
        self.assertNotIn("private_data", entry)

    async def test_failed_data_run_is_recorded_with_its_error(self) -> None:
        class FailingAgent(StubDataAgent):
            async def run_conversation(self, *args, **kwargs):
                raise RuntimeError("town offline")

        manager = self.make_manager(data_agent=FailingAgent())
        __ = await manager.delegate(agent="data", title="Mining", task="my mining level", mode="wait")
        run = manager.digest_entries()[0]["runs"][0]
        self.assertEqual(run["state"], "failed")
        self.assertIsNone(run["answer"])
        self.assertIn("town offline", run["error"])

    def test_digest_answers_are_capped_and_oldest_trimmed_first(self) -> None:
        from bot.ai_help import subagents as sub

        def manager_with(answer_sizes: list[int]) -> SubagentManager:
            manager = SubagentManager(ctx=CTX, question="q", transcript=Transcript(None, "ask"), session_id="s")
            for i, size in enumerate(answer_sizes):
                record = SubagentRecord(task_id=f"t{i + 1}", agent="data", title=f"T{i}", task=f"brief {i}")
                record.state = "completed"
                record.summary = "x" * size
                record.runs = [{"question": f"brief {i}", "answer": str(i % 10) * size, "state": "completed",
                                "finished_at": f"2026-12-04T10:{i:02d}:00+00:00"}]
                manager._records.append(record)
            return manager

        # Seven 3,000-char answers: each is cut to 2,000, then the two oldest are dropped.
        entries = manager_with([3_000] * 7).digest_entries()
        answers = [e["runs"][0]["answer"] for e in entries]
        self.assertEqual(answers[:2], [None, None])
        self.assertTrue(all(entries[i]["runs"][0]["answer_trimmed"] for i in (0, 1)))
        self.assertTrue(all(len(a) == sub.DIGEST_RUN_ANSWER_CHARS for a in answers[2:]))
        self.assertTrue(all(a.endswith("…") for a in answers[2:]))
        self.assertEqual(sum(len(a) for a in answers if a), sub.DIGEST_TOTAL_ANSWER_CHARS)
        self.assertEqual(len(entries[0]["summary"]), sub.DIGEST_SUMMARY_CHARS)

        # 2,000 + 4 x 2,000 + 1,000 = 11,000: only the oldest is shortened, by 1,000.
        entries = manager_with([2_000, 2_000, 2_000, 2_000, 2_000, 1_000]).digest_entries()
        oldest = entries[0]["runs"][0]
        self.assertEqual(len(oldest["answer"]), 1_000)
        self.assertTrue(oldest["answer_trimmed"])
        self.assertTrue(all("answer_trimmed" not in e["runs"][0] for e in entries[1:]))
        self.assertEqual(entries[-1]["runs"][0]["answer"], "5" * 1_000, "the newest answer survives whole")

    async def test_finished_research_child_links_job_and_briefs_follow_ups(self) -> None:
        queue = ResearchQueue(mock.AsyncMock(return_value="verified"))
        manager = self.make_manager(queue=queue)
        __ = await manager.delegate(agent="researcher", title="Sailing exp", task="sailing exp formula")
        record = manager._records[0]
        job = queue.get_job(record.research_job_id)
        assert job is not None
        job_transcript = Transcript(None, "research", session_id=job.session_id)
        job_transcript.tool_call("researcher", "get_town_bot_state", {"channel": "town1"}, {"ok": True}, 0.01)
        job.transcript = job_transcript
        job.status = "done"
        job.answer = "Sailing exp is level x 25."
        job.notes_written = ["game/sailing-exp.md"]
        job.draft_title = "Sailing exp table"
        manager.on_research_done(job)

        entry = manager.digest_entries()[0]
        self.assertEqual(entry["child_session_id"], job.session_id)
        self.assertEqual(entry["runs"][0]["answer"], "Sailing exp is level x 25.")
        self.assertEqual(entry["runs"][0]["question"], "sailing exp formula")
        self.assertEqual(entry["notes_written"], ["game/sailing-exp.md"])
        self.assertTrue(entry["private_data"], "the job's own private lookup reaches the parent's digest")

        with self.assertRaises(ToolError) as caught:
            __ = await manager.message("t1", "also check rested exp")
        note = str(caught.exception)
        self.assertIn("already finished", note)
        self.assertIn("Sailing exp is level x 25.", note)
        self.assertIn("game/sailing-exp.md", note)
        self.assertIn("Sailing exp table", note)
        self.assertIn("existing_note_path", note)

    async def test_completion_notice_includes_researcher_draft(self) -> None:
        record = SubagentRecord(task_id="t2", agent="researcher", title="Sailing exp", task="brief")
        record.state = "completed"
        record.summary = "Sailing exp = level x 25."
        record.draft_title = "Sailing exp table"
        record.draft_content = "<<< sneaky\n| Level | Exp |\n| --- | --- |\n| 50 | 1250 |"
        record.notes_written = ["game/sailing-exp.md"]
        notice = format_completion_notice(record)
        self.assertIn('[Subagent t2 (researcher: "Sailing exp") completed]', notice)
        self.assertIn("Sailing exp = level x 25.", notice)
        self.assertIn("<<<DOC", notice)
        self.assertNotIn("<<< sneaky", notice, "embedded fences are neutralized")
        self.assertIn("game/sailing-exp.md", notice)


class ParkingAndFallbackTests(OrchestratorBase):
    async def test_researcher_park_posts_interim_ack_and_wakes(self) -> None:
        sent: list[str] = []

        async def reply_fn(msg: str) -> None:
            sent.append(msg)

        session = AskSession(CTX, reply_fn=reply_fn, max_steers=3)
        parked_children: list[list[str]] = []

        def on_park(children: list[str]) -> None:
            parked_children.append(list(children))

        gate = asyncio.Event()

        async def runner(job: ResearchJob) -> str:
            await gate.wait()
            return "Sailing exp is level x 25, verified."

        queue = ResearchQueue(runner)

        async def release_soon() -> None:
            await asyncio.sleep(0.05)
            gate.set()

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "researcher", "title": "Sailing exp",
                                     "task": "the exact sailing exp formula"})),
            text("Your mining is 82 — I'm checking the code for the exact drop formula and will ping you!"),
            text("Your Mining is 82 and sailing exp is level x 25, verified from the code."),
        ])
        queue.start()
        releaser = asyncio.create_task(release_soon())
        try:
            orch = Orchestrator(
                client, "small", self.kb,
                research=lambda topic, reason, existing, ctx, question, parent, requester=None, **_kwargs: queue.submit(
                    topic, reason, existing, requester or Requester(ctx, question, None, parent),
                ),
                research_queue=queue,
            )
            result = await orch.ask(
                CTX, "my mining level and the sailing exp formula", Transcript(None, "ask"),
                session=session, on_park=on_park,
            )
        finally:
            await releaser
            await queue.stop()
        # Exactly one interim ack, sanitized, through the session's reply channel.
        self.assertEqual(len(sent), 1)
        self.assertIn("checking the code", sent[0])
        self.assertEqual(result.interim_replies, [sent[0].removeprefix("[AI] ").removesuffix(SESSIONS_HINT)])
        self.assertTrue(sent[0].endswith(SESSIONS_HINT), "the park ack points to !aisessions")
        self.assertEqual(result.reply, "Your Mining is 82 and sailing exp is level x 25, verified from the code.")
        self.assertEqual(parked_children, [["t1 [researcher]: Sailing exp"]])
        self.assertEqual(session.state, "working", "state restored after the wake")
        self.assertIn("Sailing exp is level x 25", client.requests[2]["messages"][-1]["content"])

    async def _ask_with_audit(
        self, force_total: int | None = None, **limits: int,
    ) -> tuple[Any, Transcript, list[str], ScriptedClient]:
        """Delegates an audit in the first turn's second step, as live asks do.

        `force_total` sets `max_total_steps` after construction, past the clamp.
        """
        sent: list[str] = []

        async def reply_fn(msg: str) -> None:
            sent.append(msg)

        session = AskSession(CTX, reply_fn=reply_fn, max_steers=3)
        gate = asyncio.Event()

        async def runner(job: ResearchJob) -> str:
            await gate.wait()
            return "Corrected: the ring has Melee Power 35."

        queue = ResearchQueue(runner)

        def submit(topic, issue, existing, ctx, question, parent, requester=None, **_kwargs):
            return queue.submit(
                topic, "knowledge audit", existing, requester or Requester(ctx, question, None, parent),
                mode="audit", suspected_issue=issue,
            )

        client = ScriptedClient([
            calls(("kb_search", {"query": "ring power"})),
            calls(("delegate_task", {"agent": "audit", "title": "Ring power", "task": "check the ring's power",
                                     "suspected_issue": "it has 38 power"})),
            text("Checking the item stats now, will ping you."),
            text("The ring has Melee Power 35, so Power +18% adds 6."),
        ])

        async def release_soon() -> None:
            await asyncio.sleep(0.05)
            gate.set()

        queue.start()
        releaser = asyncio.create_task(release_soon())
        transcript = Transcript(None, "ask")
        try:
            orch = Orchestrator(
                client, "small", self.kb, audit=submit, research_queue=queue, update_nudge=5.0, **limits,
            )
            if force_total is not None:
                orch.max_total_steps = force_total
            result = await orch.ask(CTX, "the ring has 38 power", transcript, session=session, on_park=lambda _c: None)
        finally:
            await releaser
            await queue.stop()
        return result, transcript, sent, client

    async def test_exhausted_budget_still_parks_on_an_audit_and_answers_its_result(self) -> None:
        # Live had max_steps >= max_total_steps: the first turn used the whole budget,
        # the ask ended without parking, and the audit's answer went straight to chat.
        # The clamp is bypassed so the first turn really spends everything.
        result, transcript, sent, client = await self._ask_with_audit(
            force_total=5, max_steps=5, steps_per_wake=3,
        )
        kinds = [e["kind"] for e in transcript.events]
        self.assertIn("waiting_for_children", kinds)
        self.assertNotIn("fallback_post", kinds)
        self.assertEqual(sent, ["[AI] Checking the item stats now, will ping you." + SESSIONS_HINT])
        self.assertEqual(result.reply, "The ring has Melee Power 35, so Power +18% adds 6.")
        self.assertIn("Melee Power 35", client.requests[-1]["messages"][-1]["content"])

    async def test_audit_result_answers_in_session_with_default_limits(self) -> None:
        result, transcript, sent, _client = await self._ask_with_audit(max_steps=5, steps_per_wake=3)
        self.assertIn("waiting_for_children", [e["kind"] for e in transcript.events])
        self.assertEqual(sent, ["[AI] Checking the item stats now, will ping you." + SESSIONS_HINT])
        self.assertEqual(result.reply, "The ring has Melee Power 35, so Power +18% adds 6.")

    def test_total_steps_below_first_turn_plus_a_wake_is_raised(self) -> None:
        orch = Orchestrator(ScriptedClient([]), "small", self.kb, max_steps=5, steps_per_wake=3, max_total_steps=5)
        self.assertEqual(orch.max_total_steps, 8)
        orch = Orchestrator(ScriptedClient([]), "small", self.kb, max_steps=5, steps_per_wake=3, max_total_steps=16)
        self.assertEqual(orch.max_total_steps, 16)

    async def test_researcher_multi_user_dedup_wakes_both_parents(self) -> None:
        gate = asyncio.Event()

        async def runner(job: ResearchJob) -> str:
            await gate.wait()
            return "sailing exp verified"

        queue = ResearchQueue(runner)
        sent: list[str] = []

        async def send(msg: str) -> None:
            sent.append(msg)

        def make(user: str, uid: str) -> SubagentManager:
            def submit(topic, reason, existing, c, question, parent, requester=None, **_kwargs):
                return queue.submit(topic, reason, existing, requester or Requester(c, question, send, parent))

            return SubagentManager(
                ctx=_ctx(user, uid), question=f"{user} question", transcript=Transcript(None, "ask"),
                session_id=f"sess-{user}", submit_research=submit, submit_audit=submit,
                research_queue=queue, make_send=lambda c: send,
            )

        alice_mgr = make("alice", "1001")
        bob_mgr = make("bob", "2002")
        a = await alice_mgr.delegate(agent="researcher", title="Sailing exp", task="the sailing exp formula")
        b = await bob_mgr.delegate(agent="researcher", title="Sailing exp", task="what is the formula for sailing exp")
        self.assertEqual(a["status"], "queued")
        self.assertEqual(b["status"], "queued", "dedup joins the same job")
        self.assertEqual(b["research_job_id"], a["research_job_id"])
        self.assertEqual(len(queue.get_job(a["research_job_id"]).subscribers), 2)

        queue.start()

        async def release_soon() -> None:
            await asyncio.sleep(0.05)
            gate.set()

        releaser = asyncio.create_task(release_soon())
        try:
            __ = await alice_mgr.wait_for_event()
            __ = await bob_mgr.wait_for_event()
        finally:
            await releaser
            await queue.stop()
        for mgr in (alice_mgr, bob_mgr):
            records = mgr.drain_new_completions()
            self.assertEqual(records[0].state, "completed")
            self.assertEqual(records[0].summary, "sailing exp verified")
        self.assertEqual(sent, [], "both parents were alive, so the queue never posted directly")

    async def test_crashed_parent_falls_back_to_direct_posting(self) -> None:
        sent: list[str] = []

        async def send(msg: str) -> None:
            sent.append(msg)

        queue = ResearchQueue(mock.AsyncMock(return_value="sailing exp verified"))
        manager = SubagentManager(
            ctx=CTX, question="sailing?", transcript=Transcript(None, "ask"), session_id="sess-1",
            submit_research=lambda topic, reason, existing, c, question, parent, requester=None, **_kwargs: queue.submit(
                topic, reason, existing, requester or Requester(c, question, send, parent),
            ),
            research_queue=queue, make_send=lambda c: send,
        )
        __ = await manager.delegate(agent="researcher", title="Sailing exp", task="sailing exp formula")
        # The parent orchestrator dies while the job is still queued.
        await manager.close()
        queue.start()
        try:
            for _ in range(200):
                if sent:
                    break
                await asyncio.sleep(0.01)
        finally:
            await queue.stop()
        self.assertEqual(sent, ["[AI] sailing exp verified"], "the queue posted the answer directly")

    async def test_standalone_audit_without_parent_posts_directly(self) -> None:
        sent: list[str] = []

        async def send(msg: str) -> None:
            sent.append(msg)

        queue = ResearchQueue(mock.AsyncMock(return_value="audit verified"))
        ticket = queue.submit(
            "dungeon auto-join cost", "knowledge audit", None,
            Requester(CTX, "!aiaudit dungeon auto-join cost", send, ""),
            mode="audit", suspected_issue="cost may have changed",
        )
        self.assertEqual(ticket.status, "queued")
        queue.start()
        try:
            for _ in range(200):
                if sent:
                    break
                await asyncio.sleep(0.01)
        finally:
            await queue.stop()
        self.assertEqual(sent, ["[AI] audit verified"])

    async def test_cross_loop_wakeup_from_worker_loop(self) -> None:
        """The queue runs on its own loop/thread; the parked parent still wakes."""
        started = threading.Event()

        async def runner(job: ResearchJob) -> str:
            await asyncio.sleep(0.05)
            return "cross-loop sailing exp verified"

        queue = ResearchQueue(runner)
        worker_loop = asyncio.new_event_loop()

        async def start_queue() -> None:
            queue.start()

        def run_worker() -> None:
            asyncio.set_event_loop(worker_loop)
            worker_loop.run_until_complete(start_queue())
            started.set()
            worker_loop.run_forever()

        thread = threading.Thread(target=run_worker, name="research-worker-loop", daemon=True)
        thread.start()
        self.assertTrue(started.wait(timeout=2))
        client = ScriptedClient([
            calls(("delegate_task", {"agent": "researcher", "title": "Sailing exp",
                                     "task": "sailing exp formula cross loop"})),
            text("Checking the code, I'll ping you shortly."),
            text("Sailing exp verified from the code."),
        ])
        try:
            orch = Orchestrator(
                client, "small", self.kb,
                research=lambda topic, reason, existing, ctx, question, parent, requester=None, **_kwargs: queue.submit(
                    topic, reason, existing, requester or Requester(ctx, question, None, parent),
                ),
                research_queue=queue,
            )
            result = await orch.ask(CTX, "sailing exp cross loop?", Transcript(None, "ask"))
        finally:
            future = asyncio.run_coroutine_threadsafe(queue.stop(), worker_loop)
            __ = future.result(timeout=5)
            worker_loop.call_soon_threadsafe(worker_loop.stop)
            thread.join(timeout=5)
            worker_loop.close()
        self.assertIn("cross-loop sailing exp verified", client.requests[2]["messages"][-1]["content"])
        self.assertEqual(result.reply, "Sailing exp verified from the code.")


class SteerBackgroundingTests(OrchestratorBase):
    """A steer interrupting an awaited child backgrounds it; task_wait picks it up."""

    def _blocking_agent(self, started: asyncio.Event, blocker: asyncio.Event, answer: str) -> Any:
        class SignallingAgent(StubDataAgent):
            async def run_conversation(self, messages, ctx, **kwargs):
                started.set()
                return await super().run_conversation(messages, ctx, **kwargs)

        return SignallingAgent(blocker=blocker, answer=answer)

    async def test_wait_delegation_interrupted_by_steer_then_task_wait_inline_result(self) -> None:
        sent: list[str] = []

        async def reply_1(msg: str) -> None:
            sent.append(f"m1:{msg}")

        async def reply_2(msg: str) -> None:
            sent.append(f"m2:{msg}")

        session = AskSession(CTX, reply_fn=reply_1, max_steers=3)
        data_started = asyncio.Event()
        release_data = asyncio.Event()
        agent = self._blocking_agent(data_started, release_data, "Mining 900: no headwear bonus.")

        async def steer_when_data_starts() -> None:
            await data_started.wait()
            __ = session.steer("I meant mining at level 900 actually", message_id="msg-2", reply_fn=reply_2)

        def release_then_ack_and_wait(_messages: list[dict]) -> object:
            release_data.set()
            return calls(
                ("send_chat_update", {"message": "Got it, checking Mining 900 headwear instead!"}),
                ("task_wait", {"task_id": "t1"}),
            )

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "Gathering headwear",
                                     "task": "best gathering headwear", "mode": "wait"})),
            release_then_ack_and_wait,
            text("No headwear has a built-in Mining bonus."),
        ])
        orch = Orchestrator(client, "small", self.kb, data_agent=agent)
        steerer = asyncio.create_task(steer_when_data_starts())
        try:
            transcript = Transcript(None, "ask")
            result = await orch.ask(CTX, "best gathering headwear?", transcript, session=session)
        finally:
            await steerer

        self.assertFalse(agent.cancelled, "the steered data child must keep running, not cancel")
        self.assertEqual(result.reply, "No headwear has a built-in Mining bonus.")
        # Step 1: the steer interrupted the inline wait; the child was backgrounded.
        backgrounded = client.tool_results(1)[0]
        self.assertEqual(backgrounded["status"], "running")
        self.assertEqual(backgrounded["interrupted_by"], "steer")
        self.assertIn("NOT cancelled", backgrounded["message"])
        self.assertIn("task_wait", backgrounded["message"])
        # The steer message was injected before the second completion call.
        wake_msg = client.requests[1]["messages"][-1]
        self.assertEqual(wake_msg["role"], "user")
        self.assertIn("I meant mining at level 900", wake_msg["content"])
        # Step 2: the ack went out and task_wait returned the finished result inline.
        step2 = client.tool_results(2)
        self.assertTrue(step2[0]["sent"])
        self.assertEqual(step2[1]["status"], "completed")
        self.assertEqual(step2[1]["summary"], "Mining 900: no headwear bonus.")
        self.assertEqual(sent, ["m2:[AI] Got it, checking Mining 900 headwear instead!"])
        # Exactly one backgrounding event, and no duplicate completion notice anywhere.
        backgroundings = [
            (e.get("task_id"), e.get("reason"))
            for e in transcript.iter_events() if e["kind"] == "subagent_backgrounded"
        ]
        self.assertEqual(backgroundings, [("t1", "steer")])
        for req in client.requests:
            for message in req["messages"]:
                self.assertNotIn("[Subagent t1", str(message.get("content")))

    async def test_task_wait_interrupted_by_second_steer_backgrounds_again(self) -> None:
        session = AskSession(CTX, max_steers=3)
        data_started = asyncio.Event()
        release_data = asyncio.Event()
        agent = self._blocking_agent(data_started, release_data, "Mining 900: no headwear bonus.")

        async def steer_first_when_data_starts() -> None:
            await data_started.wait()
            __ = session.steer("first: mining at 900", message_id="msg-2")

        async def steer_second_soon() -> None:
            await asyncio.sleep(0.05)
            __ = session.steer("second: also show fishing", message_id="msg-3")

        def release_then_wait(_messages: list[dict]) -> object:
            release_data.set()
            return calls(("task_wait", {"task_id": "t1"}))

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "Slow lookup", "task": "slow lookup",
                                     "mode": "wait"})),
            calls(("task_wait", {"task_id": "t1"})),
            release_then_wait,
            text("Mining 900 checked; fishing noted."),
        ])
        orch = Orchestrator(client, "small", self.kb, data_agent=agent)
        first = asyncio.create_task(steer_first_when_data_starts())
        second = asyncio.create_task(steer_second_soon())
        try:
            transcript = Transcript(None, "ask")
            result = await orch.ask(CTX, "best gathering headwear?", transcript, session=session)
        finally:
            await first
            await second

        self.assertFalse(agent.cancelled, "repeated backgrounding must never cancel the child")
        self.assertEqual(result.reply, "Mining 900 checked; fishing noted.")
        # Both waits were interrupted by a steer and backgrounded the child again.
        self.assertEqual(client.tool_results(1)[0]["interrupted_by"], "steer")
        again = client.tool_results(2)[0]
        self.assertEqual(again["status"], "running")
        self.assertEqual(again["interrupted_by"], "steer")
        self.assertIn("NOT cancelled", again["message"])
        # The final task_wait returned the completed result inline, so no completion notice.
        final_wait = client.tool_results(3)[0]
        self.assertEqual(final_wait["status"], "completed")
        self.assertEqual(final_wait["summary"], "Mining 900: no headwear bonus.")
        backgroundings = [
            (e.get("task_id"), e.get("reason"))
            for e in transcript.iter_events() if e["kind"] == "subagent_backgrounded"
        ]
        self.assertEqual(backgroundings, [("t1", "steer"), ("t1", "steer")])
        for req in client.requests:
            for message in req["messages"]:
                self.assertNotIn("[Subagent t1", str(message.get("content")))

    async def test_steer_wake_injects_message_before_first_completion_and_budget_is_live(self) -> None:
        sent: list[str] = []

        async def reply_1(msg: str) -> None:
            sent.append(f"m1:{msg}")

        async def reply_2(msg: str) -> None:
            sent.append(f"m2:{msg}")

        session = AskSession(CTX, reply_fn=reply_1, max_steers=3)
        release_data = asyncio.Event()
        agent = StubDataAgent(blocker=release_data, answer="Mining is 82.")

        async def steer_then_release() -> None:
            await asyncio.sleep(0.05)
            __ = session.steer("also show my woodcutting", message_id="msg-2", reply_fn=reply_2)
            await asyncio.sleep(0.10)
            release_data.set()

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "Mining level", "task": "my mining level"})),
            text("Checking your mining level now."),
            calls(("send_chat_update", {"message": "Got it, adding woodcutting too."})),
            text("Still checking, one moment."),
            text("Your Mining is 82 and Woodcutting is 50."),
        ])
        orch = Orchestrator(client, "small", self.kb, data_agent=agent)
        background = asyncio.create_task(steer_then_release())
        try:
            transcript = Transcript(None, "ask")
            result = await orch.ask(CTX, "my mining level?", transcript, session=session)
        finally:
            await background

        # The steer message was injected before the wake turn's first completion:
        # the message list ends with the user steer, not the parked assistant reply.
        wake = client.requests[2]["messages"]
        self.assertEqual(wake[-1]["role"], "user")
        self.assertIn("also show my woodcutting", wake[-1]["content"])
        self.assertEqual(wake[-2]["role"], "assistant")
        # The send_chat_update budget was live immediately in the wake turn.
        self.assertTrue(client.tool_results(3)[0]["sent"])
        # The first turn's text went out as the opening update, then one post per
        # steer: the wake turn's end text was not re-posted (budget consumed).
        self.assertEqual(sent, ["m1:[AI] Checking your mining level now.", "m2:[AI] Got it, adding woodcutting too."])
        self.assertEqual(result.interim_replies, ["Checking your mining level now.", "Got it, adding woodcutting too."])
        self.assertEqual(result.reply, "Your Mining is 82 and Woodcutting is 50.")
        self.assertFalse(agent.cancelled, "the parked child kept running through the steer wake")
        parks = [e for e in transcript.events if e["kind"] == "waiting_for_children"]
        self.assertEqual(len(parks), 2, "parked once before the steer and once after")
        self.assertIn("[Subagent t1 (data", client.requests[4]["messages"][-1]["content"])
        self.assertEqual(session.state, "working", "state restored after the final wake")

    async def test_steer_ack_text_without_send_chat_update_posts_once_and_re_parks(self) -> None:
        sent: list[str] = []

        async def reply_1(msg: str) -> None:
            sent.append(f"m1:{msg}")

        async def reply_2(msg: str) -> None:
            sent.append(f"m2:{msg}")

        session = AskSession(CTX, reply_fn=reply_1, max_steers=3)
        release_data = asyncio.Event()
        agent = StubDataAgent(blocker=release_data, answer="Mining is 82.")

        async def steer_then_release() -> None:
            await asyncio.sleep(0.05)
            __ = session.steer("also show my woodcutting", message_id="msg-2", reply_fn=reply_2)
            await asyncio.sleep(0.10)
            release_data.set()

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "Mining level", "task": "my mining level"})),
            text("Checking your mining level now."),
            text("Got it, I'll add woodcutting when the lookup lands."),
            text("Your Mining is 82 and Woodcutting is 50."),
        ])
        orch = Orchestrator(client, "small", self.kb, data_agent=agent)
        background = asyncio.create_task(steer_then_release())
        try:
            transcript = Transcript(None, "ask")
            result = await orch.ask(CTX, "my mining level?", transcript, session=session)
        finally:
            await background

        # The wake turn's first completion saw the injected steer message first.
        wake = client.requests[2]["messages"]
        self.assertEqual(wake[-1]["role"], "user")
        self.assertIn("also show my woodcutting", wake[-1]["content"])
        self.assertEqual(wake[-2]["role"], "assistant")
        # The model's ack text was posted exactly once without any send_chat_update call,
        # after the first turn's text went out as the opening update.
        expected_ack = "Got it, I'll add woodcutting when the lookup lands."
        self.assertEqual(sent, ["m1:[AI] Checking your mining level now.", f"m2:[AI] {expected_ack}"])
        self.assertEqual(result.interim_replies, ["Checking your mining level now.", expected_ack])
        self.assertTrue(any(
            e["kind"] == "chat_update" and e.get("via") == "steer" and e.get("text") == expected_ack
            for e in transcript.iter_events()
        ))
        self.assertEqual(result.reply, "Your Mining is 82 and Woodcutting is 50.")
        self.assertFalse(agent.cancelled, "the parked child kept running through the steer wake")
        parks = [e for e in transcript.events if e["kind"] == "waiting_for_children"]
        self.assertEqual(len(parks), 2, "one park before the steer, one after the posted ack")
        self.assertIn("[Subagent t1 (data", client.requests[3]["messages"][-1]["content"])
        self.assertEqual(session.state, "working", "state restored after the final wake")


class NudgeParkingTests(OrchestratorBase):
    """A park on data children times out into a nudge turn when the chatter has waited."""

    async def _ask(self, steps: list[Any], *, nudge: float, release: asyncio.Event) -> tuple[Any, list[str], Transcript]:
        sent: list[str] = []

        async def on_update(msg: str) -> None:
            sent.append(msg)

        client = ScriptedClient(steps)
        self.client = client
        agent = StubDataAgent(blocker=release, answer="Mining is 82.")
        orch = Orchestrator(client, "small", self.kb, data_agent=agent, update_nudge=nudge)
        transcript = Transcript(None, "ask")
        result = await orch.ask(CTX, "my mining level?", transcript, on_update=on_update)
        return result, sent, transcript

    @staticmethod
    def _nudges(transcript: Transcript) -> list[tuple[str, bool, str]]:
        return [
            (e["grant"], e["parked"], e["reason"]) for e in transcript.iter_events() if e["kind"] == "update_nudge"
        ]

    async def test_first_turn_text_posts_as_the_opening_update_when_it_parks(self) -> None:
        release = asyncio.Event()

        def park_and_release(_messages: list[dict]) -> object:
            release.set()
            return text("Looking up your mining level now.")

        result, sent, transcript = await self._ask([
            calls(("delegate_task", {"agent": "data", "title": "Mining level", "task": "my mining level"})),
            park_and_release,
            text("Your Mining is 82."),
        ], nudge=5.0, release=release)

        self.assertEqual(sent, ["[AI] Looking up your mining level now."])
        self.assertEqual(result.interim_replies, ["Looking up your mining level now."])
        self.assertTrue(any(
            e["kind"] == "chat_update" and e.get("via") == "opening" for e in transcript.iter_events()
        ))
        self.assertEqual(len(self.client.requests), 3)
        self.assertEqual(result.reply, "Your Mining is 82.")
        # The first step looked things up without posting, so it was reminded at once.
        self.assertIn("hasn't heard from you yet", self.client.requests[1]["messages"][-1]["content"])
        self.assertEqual(self._nudges(transcript), [("opening", False, "first_step")])

    async def test_update_in_the_first_step_keeps_the_park_text_quiet(self) -> None:
        release = asyncio.Event()

        def park_and_release(_messages: list[dict]) -> object:
            release.set()
            return text("Waiting on the lookup.")

        result, sent, transcript = await self._ask([
            calls(
                ("send_chat_update", {"message": "Checking your mining level!"}),
                ("delegate_task", {"agent": "data", "title": "Mining level", "task": "my mining level"}),
            ),
            park_and_release,
            text("Your Mining is 82."),
        ], nudge=5.0, release=release)

        self.assertEqual(sent, ["[AI] Checking your mining level!"])
        self.assertEqual(result.reply, "Your Mining is 82.")
        self.assertEqual(self._nudges(transcript), [])

    async def test_silent_first_park_runs_a_nudge_turn_at_once(self) -> None:
        release = asyncio.Event()

        def text_then_release(_messages: list[dict]) -> object:
            release.set()
            return text("Still checking your mining level!")

        result, sent, transcript = await self._ask([
            calls(("delegate_task", {"agent": "data", "title": "Mining level", "task": "my mining level"})),
            text(""),
            text_then_release,
            text("Your Mining is 82."),
        ], nudge=5.0, release=release)

        self.assertEqual(sent, ["[AI] Still checking your mining level!"])
        self.assertEqual(result.interim_replies, ["Still checking your mining level!"])
        nudge = self.client.requests[2]["messages"][-1]
        self.assertEqual(nudge["role"], "user")
        self.assertIn("your lookups are still running", nudge["content"])
        self.assertIn("then end your turn", nudge["content"])
        self.assertEqual(
            self._nudges(transcript),
            [("opening", False, "first_step"), ("opening", True, "first_turn")],
        )
        self.assertEqual(result.reply, "Your Mining is 82.")

    async def test_fallback_line_posts_when_the_nudge_turn_is_silent_too(self) -> None:
        release = asyncio.Event()

        def silent_then_release(_messages: list[dict]) -> object:
            release.set()
            return text("")

        result, sent, transcript = await self._ask([
            calls(("delegate_task", {"agent": "data", "title": "Mining level", "task": "my mining level"})),
            text(""),
            silent_then_release,
            text("Your Mining is 82."),
        ], nudge=0.0, release=release)

        self.assertEqual(sent, [FALLBACK_UPDATE])
        self.assertTrue(any(
            e["kind"] == "chat_update" and e.get("via") == "fallback" for e in transcript.iter_events()
        ))
        self.assertEqual(result.reply, "Your Mining is 82.")

    async def test_nudge_turn_that_sees_the_child_finish_still_answers(self) -> None:
        release = asyncio.Event()

        async def update_and_finish(_messages: list[dict]) -> object:
            release.set()
            await asyncio.sleep(0.05)
            return calls(("send_chat_update", {"message": "Still checking your mining level!"}))

        result, sent, _transcript = await self._ask([
            calls(("delegate_task", {"agent": "data", "title": "Mining level", "task": "my mining level"})),
            text(""),
            update_and_finish,
            text("Almost there."),
            text("Your Mining is 82."),
        ], nudge=0.0, release=release)

        self.assertEqual(sent, ["[AI] Still checking your mining level!"])
        self.assertEqual(result.reply, "Your Mining is 82.")
        self.assertIn("[Subagent t1 (data", self.client.requests[4]["messages"][-1]["content"])

    async def test_no_timer_wake_when_the_child_finishes_first(self) -> None:
        release = asyncio.Event()

        def park_and_release(_messages: list[dict]) -> object:
            release.set()
            return text("Looking that up.")

        result, sent, transcript = await self._ask([
            calls(("delegate_task", {"agent": "data", "title": "Mining level", "task": "my mining level"})),
            park_and_release,
            text("Your Mining is 82."),
        ], nudge=5.0, release=release)

        self.assertEqual(sent, ["[AI] Looking that up."])
        self.assertEqual(len(self.client.requests), 3)
        self.assertEqual(result.reply, "Your Mining is 82.")
        self.assertNotIn("timer", [reason for _g, _p, reason in self._nudges(transcript)])

    async def test_nudge_turns_are_off_when_the_setting_is_zero(self) -> None:
        release = asyncio.Event()

        async def release_later() -> None:
            await asyncio.sleep(0.1)
            release.set()

        releaser = asyncio.create_task(release_later())
        try:
            result, sent, transcript = await self._ask([
                calls(("delegate_task", {"agent": "data", "title": "Mining level", "task": "my mining level"})),
                text("Looking that up."),
                text("Your Mining is 82."),
            ], nudge=0.0, release=release)
        finally:
            await releaser
        # The first turn still reaches chat; only the timed nudges are off.
        self.assertEqual(sent, ["[AI] Looking that up."])
        self.assertEqual(len(self.client.requests), 3)
        self.assertNotIn("timer", [reason for _g, _p, reason in self._nudges(transcript)])


class RouterParkingTests(AsyncTestCase):
    async def test_router_prompt_shows_parked_state_and_children(self) -> None:
        from bot.ai_help.session_router import SessionRouter, _format_user_prompt

        client = ScriptedClient([
            calls(("route_message", {"action": "steer", "reason": "Cancels the running check."})),
        ])
        router = SessionRouter(client, "router")
        active = [
            ActiveSessionSummary(
                "sess-a", "best headwear for mining?", age_seconds=45.0,
                state="waiting_for_children",
                active_children=("t2 [researcher]: Sailing exp formula (running 42s)",),
            ),
            ActiveSessionSummary("sess-b", "what boost is active?", age_seconds=2.0),
        ]
        __ = await router.decide(active, "cancel that sailing check", channel_name="town1", caller_username="alice")
        prompt = client.requests[0]["messages"][1]["content"]
        self.assertIn("state=waiting_for_children", prompt)
        self.assertIn("[parked on background checks]", prompt)
        self.assertIn("live_children:", prompt)
        self.assertIn("t2 [researcher]: Sailing exp formula (running 42s)", prompt)
        self.assertIn("state=working", prompt)


class ResearcherDraftHandoffTests(AsyncTestCase):
    async def test_researcher_hands_off_draft_to_live_parent_and_skips_paste(self) -> None:
        from bot.ai_help.document import DOCUMENT_URL_PLACEHOLDER

        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        nest = base / "RavenNest"
        (nest / "src").mkdir(parents=True)
        (nest / "src" / "Sailing.cs").write_text("int Exp(int level) => level * 25;\n", encoding="utf-8")
        sandbox = SourceSandbox.from_paths(ravennest=nest)
        kb = KBStore(base / "kb")
        await kb.ensure_repo()
        paste = mock.AsyncMock(return_value="https://bin.example/never")

        client = ScriptedClient([
            calls(("src_read", {"repo": "ravennest", "path": "src/Sailing.cs"})),
            calls(("document", {"action": "write", "title": "Sailing exp table",
                                 "content": "# Sailing\n\n| Level | Exp |\n| --- | --- |\n| 50 | 1250 |"})),
            calls(("kb_write_note", {
                "path": "game/sailing-exp.md", "title": "Sailing Exp", "summary": "Exp formula.",
                "body": "Exp = level x 25.", "sources": ["ravennest:src/Sailing.cs"],
                "commit_message": "kb: sailing exp",
            })),
            text(f"Sailing exp is level x 25. Full table: {DOCUMENT_URL_PLACEHOLDER}"),
        ])
        researcher = CodeResearcher(client, "big", kb, sandbox, paste=paste)
        requester = Requester(CTX, "sailing?", None, "sess-1")
        job = ResearchJob(
            id="job-draft", topic="sailing exp formula", reason="kb miss", existing_note_path=None,
            requesters=[requester], key="sailing", created=0.0,
        )
        job.subscribers.append(ResearchSubscriber(
            loop=asyncio.get_running_loop(),
            notify=lambda _job: None,
            is_alive=lambda: True,
            adopt_requesters=[requester],
        ))
        answer = await researcher.run(job)
        self.assertEqual(job.draft_title, "Sailing exp table")
        self.assertIn("| 50 | 1250 |", job.draft_content)
        self.assertNotIn(DOCUMENT_URL_PLACEHOLDER, answer)
        self.assertIn("Sailing exp is level x 25.", answer)
        paste.assert_not_awaited()
        self.assertEqual(job.notes_written, ["game/sailing-exp.md"])
        self.tmp.cleanup()



class TaskWaitPollingTests(AsyncTestCase):
    """`task_wait` doesn't poll a child whose wait timed out; a steer allows one more wait."""

    def make_manager(self, data_agent: StubDataAgent) -> SubagentManager:
        return SubagentManager(
            ctx=CTX, question="the question", transcript=Transcript(None, "ask"),
            session_id="sess-1", data_agent=data_agent,
        )

    async def test_task_wait_refuses_after_a_timeout_until_the_child_is_steered(self) -> None:
        blocker = asyncio.Event()
        agent = StubDataAgent(blocker=blocker)
        manager = self.make_manager(agent)
        tools = {t.name: t for t in make_subagent_tools(manager)}
        timed_out = await tools["delegate_task"].handler(
            agent="data", title="Slow", task="slow lookup", mode="wait", timeout_s=0.02,
        )
        self.assertEqual(timed_out["interrupted_by"], "timeout")
        self.assertEqual(timed_out["next"], "end_turn")
        self.assertIn("END YOUR TURN", timed_out["message"])
        self.assertNotIn("task_wait", timed_out["message"], "a timeout must not invite another wait")

        loop = asyncio.get_running_loop()
        started = loop.time()
        refused = await tools["task_wait"].handler(task_id="t1", timeout_s=45)
        self.assertLess(loop.time() - started, 1.0, "a refused task_wait must not block")
        self.assertEqual(refused["status"], "running")
        self.assertEqual(refused["refused"], "polling")
        self.assertEqual(refused["next"], "end_turn")
        self.assertIn("END YOUR TURN", refused["note"])
        self.assertIn("task_wait_refused", [e["kind"] for e in manager._transcript.events])
        self.assertFalse(agent.cancelled, "the refusal leaves the child running")

        # A steer changes the child's work, so one more inline wait is allowed.
        __ = await tools["task_message"].handler(task_id="t1", message="only mining please")
        again = await tools["task_wait"].handler(task_id="t1", timeout_s=0.02)
        self.assertEqual(again["interrupted_by"], "timeout", "the wait really blocked again")

        blocker.set()
        for _ in range(200):
            if manager._records[0].state == "completed":
                break
            await asyncio.sleep(0.01)
        done = await tools["task_wait"].handler(task_id="t1")
        self.assertEqual(done["status"], "completed", "a finished child still returns at once")
        await manager.close()

    def test_tool_descriptions_steer_timeouts_to_ending_the_turn(self) -> None:
        manager = self.make_manager(StubDataAgent())
        tools = {t.name: t for t in make_subagent_tools(manager)}
        self.assertIn("END YOUR TURN", tools["task_wait"].description)
        self.assertIn("Never use it to poll", tools["task_wait"].description)
        self.assertIn("After a TIMEOUT", tools["delegate_task"].description)


class DelegateTitleFallbackTests(AsyncTestCase):
    async def test_missing_or_blank_title_is_derived_from_the_task(self) -> None:
        manager = SubagentManager(
            ctx=CTX, question="q", transcript=Transcript(None, "ask"), session_id="sess-1",
            data_agent=StubDataAgent(),
        )
        tools = {t.name: t for t in make_subagent_tools(manager)}
        brief = "Look up alice's mining level in town1 and compare it with the town average please."
        missing = await tools["delegate_task"].handler(agent="data", task=brief)
        self.assertEqual(missing["title"], "Look up alice's mining level in town1 and…")
        blank = await tools["delegate_task"].handler(agent="data", title="   ", task="Mining level.")
        self.assertEqual(blank["title"], "Mining level")
        given = await tools["delegate_task"].handler(agent="data", title="Alice mining", task=brief)
        self.assertEqual(given["title"], "Alice mining")
        schema = next(t for t in make_subagent_tools(manager) if t.name == "delegate_task").parameters
        self.assertIn("title", schema["properties"], "the schema still asks for a title")
        await manager.close()

    def test_title_from_task_cuts_long_words(self) -> None:
        self.assertEqual(title_from_task("short brief."), "short brief")
        long_title = title_from_task("x" * 200)
        self.assertEqual(len(long_title), TITLE_FROM_TASK_CHARS)
        self.assertTrue(long_title.endswith("…"))
        self.assertEqual(title_from_task(""), "")


class ParkLimitTests(OrchestratorBase):
    async def test_park_expires_cancels_hung_data_child_and_answers_with_what_arrived(self) -> None:
        quick = StubDataAgent(answer="Total players: 191.")
        hung = asyncio.Event()

        class TwoSpeedAgent(StubDataAgent):
            async def run_conversation(self, messages, ctx, **kwargs):
                if "hang" in messages[-1]["content"]:
                    try:
                        await hung.wait()
                    except asyncio.CancelledError:
                        self.cancelled = True
                        raise
                    return "never"
                return await quick.run_conversation(messages, ctx, **kwargs)

        agent = TwoSpeedAgent()
        client = ScriptedClient([
            calls(
                ("delegate_task", {"agent": "data", "title": "Players", "task": "count players"}),
                ("delegate_task", {"agent": "data", "title": "History", "task": "hang forever"}),
            ),
            text("Checking both now."),
            text("191 players so far; the history lookup is still going."),
            text("There are 191 players; I couldn't get the history lookup."),
        ])
        transcript = Transcript(None, "ask")
        orch = Orchestrator(client, "small", self.kb, data_agent=agent, max_park_seconds=0.2)
        result = await asyncio.wait_for(orch.ask(CTX, "players and history", transcript), timeout=10)
        self.assertEqual(result.reply, "There are 191 players; I couldn't get the history lookup.")
        self.assertTrue(agent.cancelled, "the hung child was cancelled")
        kinds = [e["kind"] for e in transcript.events]
        self.assertIn("park_expired", kinds)
        expired = next(e for e in transcript.events if e["kind"] == "park_expired")
        self.assertEqual(expired["cancelled"], ["t2"])
        # The completed child's result reached the model before the park expired.
        self.assertIn("Total players: 191.", client.requests[2]["messages"][-1]["content"])
        last_prompt = str(client.requests[3]["messages"])
        self.assertIn("last turn", last_prompt)
        self.assertIn("t2 (History)", last_prompt)

    async def test_park_without_cap_waits_for_the_child(self) -> None:
        blocker = asyncio.Event()
        agent = StubDataAgent(blocker=blocker)

        async def release_later() -> None:
            await asyncio.sleep(0.3)
            blocker.set()

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "Slow", "task": "slow lookup"})),
            text("Checking."),
            text("Your Mining is 82."),
        ])
        transcript = Transcript(None, "ask")
        releaser = asyncio.create_task(release_later())
        try:
            orch = Orchestrator(client, "small", self.kb, data_agent=agent, max_park_seconds=None)
            result = await orch.ask(CTX, "slow question", transcript)
        finally:
            await releaser
        self.assertEqual(result.reply, "Your Mining is 82.")
        self.assertNotIn("park_expired", [e["kind"] for e in transcript.events])

    async def test_data_result_after_budget_is_answered_while_a_check_still_runs(self) -> None:
        # bf7b069af975: the budget was spent, a researcher kept the ask parked, and a
        # data child's result ended the ask with the previous turn's "both are running".
        gate = asyncio.Event()

        async def runner(job: ResearchJob) -> str:
            await gate.wait()
            return "Gathering finds were always server-side."

        queue = ResearchQueue(runner)
        data_gate = asyncio.Event()
        agent = StubDataAgent(blocker=data_gate, answer="Average with bots: 298.5.")
        client = ScriptedClient([
            calls(
                ("delegate_task", {"agent": "researcher", "title": "Gathering history", "task": "gathering history"}),
                ("delegate_task", {"agent": "data", "title": "Avg with bots", "task": "average with bots"}),
            ),
            text("Both checks are running now."),
            text("With bots the average is 298.5; the history check is still running."),
            text("With bots the average is 298.5, and gathering finds were always server-side."),
        ])

        async def release() -> None:
            await asyncio.sleep(0.05)
            data_gate.set()
            await asyncio.sleep(0.2)
            gate.set()

        queue.start()
        releaser = asyncio.create_task(release())
        try:
            orch = Orchestrator(
                client, "small", self.kb, data_agent=agent,
                research=lambda topic, reason, existing, ctx, question, parent, requester=None, **_kw: queue.submit(
                    topic, reason, existing, requester or Requester(ctx, question, None, parent),
                ),
                research_queue=queue, max_steps=2, steps_per_wake=1,
            )
            orch.max_total_steps = 2
            result = await asyncio.wait_for(
                orch.ask(CTX, "avg with bots and gathering history", Transcript(None, "ask"), on_park=lambda _c: None),
                timeout=10,
            )
        finally:
            await releaser
            await queue.stop()
        self.assertIn("Average with bots: 298.5.", client.requests[2]["messages"][-1]["content"])
        self.assertEqual(result.reply, "With bots the average is 298.5, and gathering finds were always server-side.")

    async def test_research_ack_posts_when_data_child_finishes_in_same_turn(self) -> None:
        # 4fbceb89494b: t1 (data) finished during Turn 1 right before Turn 1 delegated
        # t2 (researcher) and returned its short ack. Skipping the park ack when
        # `pending` was non-empty dropped Turn 1's ack and caused Turn 2's full brief
        # to be posted as the park update instead.
        research_gate = asyncio.Event()

        async def runner(job: ResearchJob) -> str:
            await research_gate.wait()
            return "Strength, Craft, or Nature: +5% village exp."

        queue = ResearchQueue(runner)
        data_gate = asyncio.Event()
        agent = StubDataAgent(blocker=data_gate, answer="Ravebridge is unlocked; no story field in live data.")
        sent: list[str] = []
        parked: list[list[str]] = []

        async def on_update(msg: str) -> None:
            sent.append(msg)

        def on_park(children: list[str]) -> None:
            parked.append(children)

        async def finish_data_and_delegate_research(_messages: list[dict[str, Any]]) -> object:
            # Release t1 and let its task complete before Turn 1 spawns t2.
            data_gate.set()
            await asyncio.sleep(0.02)
            return calls((
                "delegate_task",
                {"agent": "researcher", "title": "Runestone blessing", "task": "check runestone blessing in code"},
            ))

        async def turn2_then_release_research(_messages: list[dict[str, Any]]) -> object:
            asyncio.get_running_loop().call_later(0.05, research_gate.set)
            return text("Noted Ravebridge is unlocked; still waiting on the code check.")

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "Village story state", "task": "check village story"})),
            finish_data_and_delegate_research,
            text("Checking the code for what the runestone blessing gives — I'll ping you with the details."),
            turn2_then_release_research,
            text("It's a permanent +5% village exp blessing: pick Strength, Craft, or Nature once."),
        ])

        queue.start()
        transcript = Transcript(None, "ask")
        try:
            orch = Orchestrator(
                client, "small", self.kb, data_agent=agent,
                research=lambda topic, reason, existing, ctx, question, parent, requester=None, **_kw: queue.submit(
                    topic, reason, existing, requester or Requester(ctx, question, None, parent),
                ),
                research_queue=queue,
            )
            result = await asyncio.wait_for(
                orch.ask(CTX, "explain runestone boost", transcript, on_update=on_update, on_park=on_park),
                timeout=10,
            )
        finally:
            research_gate.set()
            await queue.stop()

        self.assertEqual(
            sent,
            ["[AI] Checking the code for what the runestone blessing gives — I'll ping you with the details." + SESSIONS_HINT],
            "Turn 1's code-check ack posts immediately; Turn 2's text does not replace it",
        )
        self.assertEqual(parked, [["t2 [researcher]: Runestone blessing"]])
        turn2_notice = client.requests[3]["messages"][-1]["content"]
        self.assertIn("Ravebridge is unlocked", turn2_notice)
        self.assertIn("Still running: t2 [researcher]: Runestone blessing", turn2_notice)
        self.assertIn("will NOT be posted to chat", turn2_notice)
        self.assertNotIn("Use them for your final answer now", turn2_notice)
        turn3_notice = client.requests[4]["messages"][-1]["content"]
        self.assertIn("Use them for your final answer now", turn3_notice)
        waits = [e for e in transcript.events if e["kind"] == "waiting_for_children"]
        self.assertEqual(len(waits), 1, "stale wake event from t1 does not cause a duplicate park event")
        self.assertEqual(result.reply, "It's a permanent +5% village exp blessing: pick Strength, Craft, or Nature once.")

    async def test_silent_research_ack_posts_fallback_when_data_child_finishes_in_same_turn(self) -> None:
        research_gate = asyncio.Event()

        async def runner(job: ResearchJob) -> str:
            await research_gate.wait()
            return "Verified from code."

        queue = ResearchQueue(runner)
        data_gate = asyncio.Event()
        agent = StubDataAgent(blocker=data_gate, answer="Live data checked.")
        sent: list[str] = []

        async def on_update(msg: str) -> None:
            sent.append(msg)

        async def finish_data_and_delegate_research(_messages: list[dict[str, Any]]) -> object:
            data_gate.set()
            await asyncio.sleep(0.02)
            return calls((
                "delegate_task",
                {"agent": "researcher", "title": "Code check", "task": "check code"},
            ))

        async def turn2_then_release_research(_messages: list[dict[str, Any]]) -> object:
            asyncio.get_running_loop().call_later(0.05, research_gate.set)
            return text("Waiting for code check.")

        client = ScriptedClient([
            calls(("delegate_task", {"agent": "data", "title": "Live check", "task": "check live data"})),
            finish_data_and_delegate_research,
            text(""),
            turn2_then_release_research,
            text("Final verified answer."),
        ])

        queue.start()
        try:
            orch = Orchestrator(
                client, "small", self.kb, data_agent=agent,
                research=lambda topic, reason, existing, ctx, question, parent, requester=None, **_kw: queue.submit(
                    topic, reason, existing, requester or Requester(ctx, question, None, parent),
                ),
                research_queue=queue,
            )
            result = await asyncio.wait_for(
                orch.ask(CTX, "question?", Transcript(None, "ask"), on_update=on_update),
                timeout=10,
            )
        finally:
            research_gate.set()
            await queue.stop()

        self.assertEqual(sent, [FALLBACK_RESEARCH_UPDATE + SESSIONS_HINT])
        self.assertEqual(result.reply, "Final verified answer.")


class StaleSessionRoutingTests(AsyncTestCase):
    async def test_stale_active_session_is_never_steered(self) -> None:
        from bot.ai_help.session_router import STALE_ACTIVE_SESSION_SECONDS, SessionRouter

        client = ScriptedClient([
            calls(("route_message", {"action": "steer", "session_id": "old", "reason": "follow-up"})),
        ])
        router = SessionRouter(client, "router")
        active = [
            ActiveSessionSummary(
                "old", "has it always been like this?", age_seconds=STALE_ACTIVE_SESSION_SECONDS + 7400,
                state="waiting_for_children",
            ),
        ]
        decision = await router.decide(active, "so if you included the bots what would the avg be")
        self.assertEqual(decision.action, "new_session")
        self.assertEqual(client.requests, [], "no router call is needed once nothing is routable")

    async def test_stale_session_is_left_out_of_the_prompt_and_ages_read_as_minutes(self) -> None:
        from bot.ai_help.session_router import SessionRouter

        client = ScriptedClient([
            calls(("route_message", {"action": "steer", "session_id": "old", "reason": "follow-up"})),
        ])
        router = SessionRouter(client, "router")
        active = [
            ActiveSessionSummary("old", "hung question", age_seconds=9206.8, state="waiting_for_children"),
            ActiveSessionSummary("fresh", "boost question", age_seconds=754.0),
        ]
        decision = await router.decide(active, "and the other town?")
        prompt = client.requests[0]["messages"][1]["content"]
        self.assertNotIn("hung question", prompt)
        self.assertIn("age=12m 34s", prompt)
        # The model's pick of the stale id falls back to the newest fresh session.
        self.assertEqual(decision.action, "steer")
        self.assertEqual(decision.target_session_id, "fresh")

    def test_fresh_active_sessions_and_format_age(self) -> None:
        from bot.ai_help.session_router import format_age, fresh_active_sessions

        sessions = [
            ActiveSessionSummary("a", "q", age_seconds=10.0),
            ActiveSessionSummary("b", "q", age_seconds=5000.0),
        ]
        self.assertEqual([s.session_id for s in fresh_active_sessions(sessions, 1800)], ["a"])
        self.assertEqual(len(fresh_active_sessions(sessions, None)), 2)
        self.assertEqual(format_age(4.24), "4.2s")
        self.assertEqual(format_age(9206.8), "2h 33m")

if __name__ == "__main__":
    unittest.main()
