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
from bot.ai_help.researcher import ResearchJob, ResearchQueue
from bot.ai_help.session_store import SessionHistoryStore
from bot.ai_help.subagents import SubagentManager, make_subagent_tools
from bot.ai_help.transcript import (
    AI_HELP_LOG_FORMAT,
    CURRENT_TRANSCRIPT,
    SessionIdFilter,
    SessionLogHandler,
    Transcript,
    drain_writes,
    install_session_logging,
    use_transcript,
)
from bot.ai_help.types import AskContext, Requester
from tests.ai_help_fakes import ScriptedClient, calls, text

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


class LiveTranscriptTests(unittest.IsolatedAsyncioTestCase):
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
        listed = await store.list_sessions("100", "town1")
        self.assertEqual([s["session_id"] for s in listed], [finished.session_id])
        out = await store.read_session(finished.session_id, CTX)
        self.assertEqual(out["final_reply"], "answer")
        await running.close("later")


class SessionLogTests(unittest.IsolatedAsyncioTestCase):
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


class OneLinePerActionTests(unittest.IsolatedAsyncioTestCase):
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
        self.assertEqual(sum(1 for r in records if r["kind"] == "tool_call" and r["agent"] == "orchestrator"), 2)
        self.assertNotIn("delegate", kinds)
        self.assertNotIn("subagent_spawn", kinds, "the spawns are folded into their tool calls")
        calls_by_agent = {
            r["arguments"]["agent"]: r for r in records if r["kind"] == "tool_call" and r["agent"] == "orchestrator"
        }
        self.assertEqual([e["kind"] for e in calls_by_agent["data"]["effects"]], ["subagent_spawn"])
        research_spawn = calls_by_agent["researcher"]["effects"][0]
        self.assertEqual(research_spawn["kind"], "subagent_spawn")
        md = transcript.md_path.read_text(encoding="utf-8")
        self.assertIn("**subagent_spawn**", md)


if __name__ == "__main__":
    unittest.main()
