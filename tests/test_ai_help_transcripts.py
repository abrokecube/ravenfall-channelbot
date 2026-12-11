"""Run with: python -m unittest tests.test_ai_help_transcripts

AI help session logging: live transcript writing, per-session `.log` files and
the `[session_id]` prefix, one line per action, and the links between an
`!ask` session and its data, research and audit children.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from bot.ai_help.client import run_agent_loop
from bot.ai_help.compaction import ContextTracker
from bot.ai_help.kb import KBStore
from bot.ai_help.researcher import CodeResearcher, ResearchQueue
from bot.ai_help.sandbox import SourceSandbox
from bot.ai_help.session_store import SessionHistoryStore
from bot.ai_help.subagents import SubagentManager, make_subagent_tools
from bot.ai_help.transcript import (
    AGENT_NOTE_MAX_CHARS,
    AI_HELP_LOG_FORMAT,
    CURRENT_TOOL_CALL,
    CURRENT_TRANSCRIPT,
    SessionIdFilter,
    SessionLogHandler,
    ToolCallScope,
    Transcript,
    drain_writes,
    install_session_logging,
    use_transcript,
)
from bot.ai_help.types import AskContext, Requester, Tool
from tests.ai_help_fakes import ScriptedClient, calls, text
from tests.async_case import AsyncTestCase

CTX = AskContext(
    caller_username="alice",
    caller_user_id="1001",
    caller_role="user",
    channel_name="town1",
    channel_id="100",
    is_managed_town=True,
    message_id="msg-1",
)


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class LiveTranscriptTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.logs = Path(self.tmp.name) / "logs"

    async def asyncTearDown(self) -> None:
        drain_writes()
        self.tmp.cleanup()

    async def test_header_and_events_are_on_disk_before_close(self) -> None:
        transcript = Transcript(self.logs, "ask", channel="town1", caller="alice", question="hi?")
        transcript.event("steer", text="also boosts")
        transcript.tool_call("orchestrator", "kb_read", {"paths": ["a.md"]}, {"a.md": "x"}, 0.1)
        await transcript.flush()

        records = read_jsonl(transcript.jsonl_path)
        self.assertEqual([r["kind"] for r in records], ["header", "steer", "tool_call"])
        self.assertEqual(records[0]["question"], "hi?")
        md = transcript.md_path.read_text(encoding="utf-8")
        self.assertIn("# ask " + transcript.session_id, md)
        self.assertIn("`kb_read`", md)
        self.assertNotIn("## Result", md)

        await transcript.close("bye", outcome="answered")
        records = read_jsonl(transcript.jsonl_path)
        self.assertEqual(records[-1]["kind"], "footer")
        self.assertEqual(records[-1]["final_reply"], "bye")
        self.assertEqual(records[-1]["outcome"], "answered")
        self.assertIn("## Result", transcript.md_path.read_text(encoding="utf-8"))

    async def test_footer_records_context_length_and_limit(self) -> None:
        transcript = Transcript(self.logs, "ask")
        __ = await run_agent_loop(
            ScriptedClient([text("hi")]), model="m", messages=[{"role": "user", "content": "q"}],
            tools=[], max_steps=2, transcript=transcript, agent="orchestrator",
            context=ContextTracker(agent="orchestrator", limit=1000),
        )
        transcript.note_context("data", 300, 0)
        transcript.note_context("data", 200, 0)
        await transcript.close("hi")

        footer = read_jsonl(transcript.jsonl_path)[-1]
        self.assertEqual(footer["context"], {
            "orchestrator": {"tokens": 15, "peak": 15, "limit": 1000},
            "data": {"tokens": 200, "peak": 300, "limit": 0},
        })
        md = transcript.md_path.read_text(encoding="utf-8")
        self.assertIn("- context (orchestrator): 15 / 1,000 tokens (1.5%)", md)
        self.assertIn("- context (data): 200 tokens / off, peak 300", md)

    async def test_each_completion_records_llm_usage_in_the_jsonl_only(self) -> None:
        async def echo(x: int) -> dict:
            return {"x": x}

        transcript = Transcript(self.logs, "ask")
        __ = await run_agent_loop(
            ScriptedClient([calls(("echo", {"x": 1})), text("done")]), model="m",
            messages=[{"role": "user", "content": "q"}],
            tools=[Tool("echo", "Echo", {"type": "object", "properties": {"x": {"type": "integer"}}}, echo)],
            max_steps=2, session_id="thread-1", transcript=transcript, agent="orchestrator",
        )
        await transcript.close("done")

        records = [r for r in read_jsonl(transcript.jsonl_path) if r["kind"] == "llm_usage"]
        self.assertEqual(
            [(r["agent"], r["model"], r["prompt_tokens"], r["cached_tokens"], r["completion_tokens"],
              r["cache_hit_pct"], r["tool_choice"], r["session_id"]) for r in records],
            [("orchestrator", "m", 10, 0, 5, 0.0, "auto", "thread-1"),
             ("orchestrator", "m", 10, 2, 5, 20.0, "auto", "thread-1")],
        )
        self.assertEqual(transcript.steps, 2)
        md = transcript.md_path.read_text(encoding="utf-8")
        self.assertNotIn("llm_usage", md)
        self.assertIn("`echo`", md)

    async def test_agent_note_recorded_before_tool_calls_and_capped(self) -> None:
        async def echo(x: int) -> dict:
            return {"x": x}

        long_note = "Checking " + ("x" * (AGENT_NOTE_MAX_CHARS + 50))
        transcript = Transcript(self.logs, "data")
        __ = await run_agent_loop(
            ScriptedClient([
                calls(("echo", {"x": 1}), content="  Checking player count in town1.  "),
                calls(("echo", {"x": 2}), content="   \n  "),
                calls(("echo", {"x": 3}), content=long_note),
                text("Final answer, not a note."),
            ]),
            model="m",
            messages=[{"role": "user", "content": "q"}],
            tools=[Tool("echo", "Echo", {"type": "object", "properties": {"x": {"type": "integer"}}}, echo)],
            max_steps=4,
            transcript=transcript,
            agent="data",
        )
        await transcript.close("Final answer, not a note.")

        records = [r for r in read_jsonl(transcript.jsonl_path) if r["kind"] in ("agent_note", "tool_call")]
        self.assertEqual(
            [r["kind"] for r in records],
            ["agent_note", "tool_call", "tool_call", "agent_note", "tool_call"],
        )
        self.assertEqual(records[0]["agent"], "data")
        self.assertEqual(records[0]["text"], "Checking player count in town1.")
        self.assertEqual(len(records[3]["text"]), AGENT_NOTE_MAX_CHARS)
        self.assertTrue(records[3]["text"].endswith("…"))
        md = transcript.md_path.read_text(encoding="utf-8")
        self.assertIn("Checking player count in town1.", md)
        self.assertIn(records[3]["text"], md, "markdown timeline keeps full capped note")

    async def test_agent_note_is_never_folded_into_a_tool_call(self) -> None:
        transcript = Transcript(self.logs, "data")
        scope = ToolCallScope(transcript)
        token = CURRENT_TOOL_CALL.set(scope)
        try:
            transcript.event("agent_note", agent="data", text="Checking live town state.")
        finally:
            CURRENT_TOOL_CALL.reset(token)
        await transcript.close("done")

        self.assertEqual(scope.effects, [])
        records = [r for r in read_jsonl(transcript.jsonl_path) if r["kind"] == "agent_note"]
        self.assertEqual([r["text"] for r in records], ["Checking live town state."])

    def test_subagent_prompts_ask_for_progress_notes(self) -> None:
        from bot.ai_help import data_agent, researcher

        for prompt in (data_agent.SYSTEM_PROMPT, researcher.SYSTEM_PROMPT):
            self.assertIn("before each batch of tool calls", prompt.lower())
            self.assertIn("never put answers", prompt.lower())

    async def test_event_after_close_is_appended_and_marked_late(self) -> None:
        transcript = Transcript(self.logs, "ask")
        await transcript.close("done")
        transcript.event("subagent_complete", task_id="t1", state="completed")
        await transcript.flush()

        records = read_jsonl(transcript.jsonl_path)
        self.assertEqual([r["kind"] for r in records], ["header", "footer", "subagent_complete"])
        self.assertTrue(records[-1]["late"])
        md = transcript.md_path.read_text(encoding="utf-8")
        self.assertLess(md.index("## Result"), md.index("## After close"))
        self.assertLess(md.index("## After close"), md.index("subagent_complete"))

    async def test_no_directory_writes_nothing(self) -> None:
        transcript = Transcript(None, "ask")
        transcript.event("steer", text="x")
        await transcript.close("y")
        self.assertIsNone(transcript.jsonl_path)
        self.assertEqual(len(transcript.events), 1)

    async def test_backfill_skips_running_sessions_and_reads_late_lines(self) -> None:
        running = Transcript(self.logs, "ask", channel="town1", channel_id="100", caller="alice", question="running?")
        running.event("steer", text="x")
        finished = Transcript(self.logs, "ask", channel="town1", channel_id="100", caller="alice", question="done?")
        await finished.close("answer")
        finished.event("subagent_complete", task_id="t1", state="completed")
        await finished.flush()

        store = SessionHistoryStore(self.logs)
        listed = await store.list_sessions()
        self.assertEqual([s["session_id"] for s in listed], [finished.session_id])
        out = await store.read_session(finished.session_id, CTX)
        self.assertEqual(out["final_reply"], "answer")
        await running.close("later")


class SessionLogTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.logs = Path(self.tmp.name) / "logs"
        install_session_logging()
        self.log = logging.getLogger("bot.ai_help.test_session")
        self.parent_logger = logging.getLogger("bot.ai_help")
        self.old_level = self.parent_logger.level
        self.parent_logger.setLevel(logging.DEBUG)

    async def asyncTearDown(self) -> None:
        self.parent_logger.setLevel(self.old_level)
        drain_writes()
        self.tmp.cleanup()

    def test_install_is_idempotent(self) -> None:
        install_session_logging()
        handlers = [h for h in self.parent_logger.handlers if isinstance(h, SessionLogHandler)]
        self.assertEqual(len(handlers), 1)

    async def test_records_land_in_the_current_sessions_log(self) -> None:
        first = Transcript(self.logs, "ask", channel="town1", caller="alice")
        second = Transcript(self.logs, "research", parent_session_id=first.session_id)

        async def child() -> None:
            self.log.info("from a child task")

        async def other_session() -> None:
            with use_transcript(second):
                self.log.warning("research says hi")
                await asyncio.to_thread(self.log.info, "research thread")

        with use_transcript(first):
            self.log.info("ask started")
            await asyncio.to_thread(self.log.info, "from a worker thread")
            await asyncio.create_task(child())
            await other_session()
        self.log.info("outside any session")
        await first.close("ok", outcome="answered")
        await second.close("done")

        first_log = first.log_path.read_text(encoding="utf-8")
        second_log = second.log_path.read_text(encoding="utf-8")
        for line in ("ask started", "from a worker thread", "from a child task"):
            self.assertIn(line, first_log)
        self.assertIn("session start: ask " + first.session_id, first_log)
        self.assertIn("session end: ask " + first.session_id, first_log)
        self.assertIn("outcome=answered", first_log)
        self.assertNotIn("research says hi", first_log)
        self.assertIn("research says hi", second_log)
        self.assertIn("research thread", second_log)
        self.assertIn(f"parent={first.session_id}", second_log)
        self.assertNotIn("outside any session", first_log + second_log)
        self.assertIsNone(CURRENT_TRANSCRIPT.get())

    async def test_resumed_child_says_so_in_its_log_and_markdown(self) -> None:
        child = Transcript(self.logs, "data", parent_session_id="parent123456", task_id="t1",
                           follow_up=2, resumed_from="run123456789")
        await child.close("done")
        log = child.log_path.read_text(encoding="utf-8")
        self.assertIn("resumed follow_up=2 from=run123456789", log)
        md = child.md_path.read_text(encoding="utf-8")
        self.assertIn("- **follow_up**: 2", md)
        self.assertIn("- **resumed_from**: run123456789", md)

        fresh = Transcript(self.logs, "data", parent_session_id="parent123456", task_id="t2")
        await fresh.close("done")
        self.assertNotIn("resumed", fresh.log_path.read_text(encoding="utf-8"))

    def test_ai_help_log_lines_carry_the_session_id(self) -> None:
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(SessionIdFilter())
        handler.setFormatter(logging.Formatter(AI_HELP_LOG_FORMAT, style="{"))
        self.log.addHandler(handler)
        try:
            transcript = Transcript(None, "ask")
            with use_transcript(transcript):
                self.log.warning("OpenCode Go request failed (attempt 1)")
            self.log.warning("no session")
        finally:
            self.log.removeHandler(handler)
        lines = stream.getvalue().splitlines()
        self.assertIn(f"[{transcript.session_id}] bot.ai_help.test_session: OpenCode Go request failed", lines[0])
        self.assertIn("[-] bot.ai_help.test_session: no session", lines[1])


class StubDataAgent:
    """Answers at once; records the transcript each conversation was given."""

    def __init__(self, answer: str = "Mining is 82.", blocker: asyncio.Event | None = None):
        self.answer = answer
        self.blocker = blocker
        self.transcripts: list[Transcript | None] = []

    def build_initial_messages(self, question, ctx, *, town=None, target_user=None, document=None):
        return [{"role": "user", "content": question}]

    async def run_conversation(self, messages, ctx, *, transcript=None, session_id=None,
                               document=None, edit_token=None, drain_steer=None, max_steps=5):
        self.transcripts.append(transcript)
        logging.getLogger("bot.ai_help.test_data").info("data child looking up %s", messages[-1]["content"])
        if transcript is not None:
            transcript.tool_call("data", "get_town_bot_state", {"town": "town1"}, {"ok": True}, 0.01)
        if self.blocker is not None:
            await self.blocker.wait()
        return self.answer


async def wait_until(predicate, tries: int = 300) -> None:
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


class OneLinePerActionTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.logs = Path(self.tmp.name) / "logs"

    async def asyncTearDown(self) -> None:
        drain_writes()
        self.tmp.cleanup()

    async def test_delegations_are_one_line_each(self) -> None:
        transcript = Transcript(self.logs, "ask", channel="town1", caller="alice")
        queue = ResearchQueue(lambda job: asyncio.sleep(0, "unused"))

        def submit(topic, reason, existing, c, question, parent, requester=None, **_kwargs):
            return queue.submit(topic, reason, existing, requester or Requester(c, question, None, parent))

        manager = SubagentManager(
            ctx=CTX, question="mining?", transcript=transcript, session_id=transcript.session_id,
            data_agent=StubDataAgent(), submit_research=submit, research_queue=queue,
        )
        client = ScriptedClient([
            calls(
                ("delegate_task", {"agent": "data", "title": "Mining level", "task": "mining level?"}),
                ("delegate_task", {"agent": "researcher", "title": "Mining exp", "task": "mining exp formula"}),
            ),
            text("Checking."),
        ])
        __ = await run_agent_loop(
            client, model="small", messages=[{"role": "user", "content": "mining?"}],
            tools=make_subagent_tools(manager), max_steps=3, transcript=transcript, agent="orchestrator",
        )
        await manager.close()
        await transcript.close("Checking.")

        records = read_jsonl(transcript.jsonl_path)
        kinds = [r["kind"] for r in records]
        self.assertEqual(kinds.count("tool_call"), 2, "the data child's own calls are in its own file")
        self.assertNotIn("delegate", kinds)
        self.assertNotIn("subagent_spawn", kinds, "the spawns are folded into their tool calls")
        calls_by_agent = {r["arguments"]["agent"]: r for r in records if r["kind"] == "tool_call"}
        self.assertEqual([e["kind"] for e in calls_by_agent["data"]["effects"]], ["subagent_spawn"])
        research_spawn = calls_by_agent["researcher"]["effects"][0]
        self.assertEqual(research_spawn["kind"], "subagent_spawn")
        self.assertIn(research_spawn["research_job_id"], calls_by_agent["researcher"]["result"])
        self.assertTrue(research_spawn["child_session_id"])
        md = transcript.md_path.read_text(encoding="utf-8")
        self.assertIn("**subagent_spawn**", md)


def find_one(root: Path, pattern: str) -> Path:
    found = list(root.rglob(pattern))
    if len(found) != 1:
        raise AssertionError(f"expected one {pattern}, found {found}")
    return found[0]


class ChildSessionTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.logs = base / "logs"
        install_session_logging()
        self.parent_logger = logging.getLogger("bot.ai_help")
        self.old_level = self.parent_logger.level
        self.parent_logger.setLevel(logging.DEBUG)
        nest = base / "RavenNest"
        nest.mkdir()
        (nest / "Sailing.cs").write_text("int Exp(int level) => level * 25;\n", encoding="utf-8")
        self.sandbox = SourceSandbox.from_paths(ravennest=nest)
        self.kb = KBStore(base / "kb")
        await self.kb.ensure_repo()

    async def asyncTearDown(self) -> None:
        self.parent_logger.setLevel(self.old_level)
        drain_writes()
        self.tmp.cleanup()

    async def test_data_child_writes_its_own_linked_files(self) -> None:
        parent = Transcript(self.logs, "ask", channel="town1", caller="alice")
        data = StubDataAgent()
        manager = SubagentManager(
            ctx=CTX, question="mining?", transcript=parent, session_id=parent.session_id, data_agent=data,
        )
        with use_transcript(parent):
            out = await manager.delegate(agent="data", title="Mining level", task="mining level?", mode="wait")
        self.assertEqual(out["status"], "completed")
        await manager.close()
        await parent.close("Mining is 82.")

        child = data.transcripts[0]
        self.assertIsNot(child, parent)
        self.assertTrue(parent.used_tool("get_town_bot_state"), "the parent's digest still sees private lookups")
        child_records = read_jsonl(find_one(self.logs, f"*_data_{child.session_id}.jsonl"))
        header = child_records[0]
        self.assertEqual(header["parent_session_id"], parent.session_id)
        self.assertEqual(header["task_id"], "t1")
        self.assertEqual(header["question"], "mining level?")
        self.assertEqual([r["kind"] for r in child_records[1:]], ["tool_call", "footer"])
        self.assertEqual(child_records[-1]["outcome"], "answered")
        self.assertTrue(find_one(self.logs, f"*_data_{child.session_id}.md").is_file())
        child_log = find_one(self.logs, f"*_data_{child.session_id}.log").read_text(encoding="utf-8")
        self.assertIn("data child looking up mining level?", child_log)
        self.assertNotIn("data child looking up", parent.log_path.read_text(encoding="utf-8"))

        parent_records = read_jsonl(parent.jsonl_path)
        self.assertFalse(any(r["kind"] == "tool_call" for r in parent_records), "the child's calls are in its file")
        spawn = next(r for r in parent_records if r["kind"] == "subagent_spawn")
        done = next(r for r in parent_records if r["kind"] == "subagent_complete")
        self.assertEqual(spawn["child_session_id"], child.session_id)
        self.assertEqual(done["child_session_id"], child.session_id)

    def make_manager(self, parent: Transcript, queue: ResearchQueue, sent: list[str]) -> SubagentManager:
        async def send(msg: str) -> None:
            sent.append(msg)

        def submit(topic, reason, existing, c, question, parent_id, requester=None, **_kwargs):
            return queue.submit(topic, reason, existing, requester or Requester(c, question, send, parent_id))

        return SubagentManager(
            ctx=CTX, question="sailing?", transcript=parent, session_id=parent.session_id,
            submit_research=submit, research_queue=queue, make_send=lambda c: send,
        )

    async def test_parent_times_out_while_research_runs(self) -> None:
        release = asyncio.Event()

        async def gated(_messages):
            await release.wait()
            return text("Sailing exp is level x 25.")

        researcher = CodeResearcher(
            ScriptedClient([gated]), "big", self.kb, self.sandbox, max_steps=3,
            transcripts_dir=str(self.logs),
        )
        queue = ResearchQueue(researcher.run)
        parent = Transcript(self.logs, "ask", channel="town1", caller="alice", question="sailing?")
        sent: list[str] = []
        manager = self.make_manager(parent, queue, sent)
        out = await manager.delegate(agent="researcher", title="Sailing exp", task="sailing exp formula")
        job_id = out["research_job_id"]
        job = queue.get_job(job_id)
        queue.start()
        try:
            await wait_until(lambda: job.transcript is not None)
            # The parent gives up (its ask timed out) while the research still runs.
            await manager.close()
            await parent.close("timeout", outcome="timeout")
            release.set()
            await wait_until(lambda: bool(sent))
            await wait_until(lambda: any(e["kind"] == "fallback_post" for e in parent.events))
        finally:
            await queue.stop()
        drain_writes()
        self.assertEqual(sent, ["[AI] Sailing exp is level x 25."])

        parent_records = read_jsonl(parent.jsonl_path)
        kinds = [r["kind"] for r in parent_records]
        self.assertEqual(kinds[-3:], ["footer", "subagent_complete", "fallback_post"])
        spawn = next(r for r in parent_records if r["kind"] == "subagent_spawn")
        self.assertEqual(spawn["research_job_id"], job_id)
        self.assertEqual(spawn["child_session_id"], job.session_id)
        started = next(r for r in parent_records if r["kind"] == "research_started")
        self.assertEqual(started["research_session_id"], job.session_id)
        self.assertEqual(started["task_id"], "t1")
        complete = parent_records[-2]
        self.assertTrue(complete["late"])
        self.assertEqual(complete["state"], "completed")
        self.assertEqual(complete["research_session_id"], job.session_id)
        self.assertEqual(parent_records[-1]["channel"], "town1")
        self.assertIn("## After close", parent.md_path.read_text(encoding="utf-8"))

        research = read_jsonl(find_one(self.logs, f"*_research_{job.session_id}.jsonl"))
        header = research[0]
        self.assertEqual(header["job_id"], job_id)
        self.assertEqual(header["parent_session_id"], parent.session_id)
        self.assertEqual(header["task_id"], "t1")
        self.assertIsInstance(header["queue_wait_s"], float)
        self.assertEqual([r["kind"] for r in research[-3:]], ["footer", "chat_sent", "posted"])
        self.assertTrue(research[-1]["late"])
        self.assertEqual(research[-1]["requester"], "alice")

    async def test_live_parent_gets_the_answer_and_research_records_delivery(self) -> None:
        researcher = CodeResearcher(
            ScriptedClient([text("Verified.")]), "big", self.kb, self.sandbox, max_steps=3,
            transcripts_dir=str(self.logs),
        )
        queue = ResearchQueue(researcher.run)
        parent = Transcript(self.logs, "ask", channel="town1", caller="alice")
        sent: list[str] = []
        manager = self.make_manager(parent, queue, sent)
        out = await manager.delegate(agent="researcher", title="Sailing exp", task="sailing exp formula")
        job = queue.get_job(out["research_job_id"])
        queue.start()
        try:
            await wait_until(lambda: any(e["kind"] == "subagent_complete" for e in parent.events))
            await wait_until(lambda: job.transcript is not None and any(
                e["kind"] == "delivered" for e in job.transcript.events))
        finally:
            await queue.stop()
        await manager.close()
        await parent.close("Verified.")
        self.assertEqual(sent, [], "the live parent answers, not the queue")
        complete = next(e for e in parent.events if e["kind"] == "subagent_complete")
        self.assertEqual(complete["research_session_id"], job.session_id)
        delivered = next(e for e in job.transcript.events if e["kind"] == "delivered")
        self.assertEqual(delivered["parent_session_id"], parent.session_id)
        self.assertEqual(delivered["task_id"], "t1")

    async def test_fallback_post_after_late_wakeup_is_recorded(self) -> None:
        queue = ResearchQueue(lambda job: asyncio.sleep(0, "unused"))
        parent = Transcript(self.logs, "ask", channel="town1", caller="alice")
        sent: list[str] = []
        manager = self.make_manager(parent, queue, sent)
        out = await manager.delegate(agent="researcher", title="Sailing exp", task="sailing exp formula")
        job = queue.get_job(out["research_job_id"])
        job_transcript = Transcript(self.logs, "research", session_id=job.session_id)
        await job_transcript.close("Exp is level x 25.")
        job.transcript = job_transcript
        job.status, job.answer = "done", "Exp is level x 25."
        await manager.close()
        await parent.close("timeout")
        # The wakeup was queued while the parent was alive and runs after it closed.
        manager.on_research_done(job)
        await wait_until(lambda: bool(sent))
        await wait_until(lambda: any(e["kind"] == "fallback_post" for e in parent.events))
        self.assertEqual(sent, ["[AI] Exp is level x 25."])
        late = [e["kind"] for e in parent.events if e.get("late")]
        self.assertEqual(late, ["subagent_complete", "fallback_post"])
        self.assertEqual([e["kind"] for e in job_transcript.events if e.get("late")], ["chat_sent", "posted"])


if __name__ == "__main__":
    unittest.main()
