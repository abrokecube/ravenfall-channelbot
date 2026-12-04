"""Run with: python -m unittest tests.test_ai_help_transcripts

AI help session logging: live transcript writing, per-session `.log` files and
the `[session_id]` prefix, one line per action, and the links between an
`!ask` session and its data, research and audit children.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from bot.ai_help.session_store import SessionHistoryStore
from bot.ai_help.transcript import Transcript, drain_writes
from bot.ai_help.types import AskContext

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


if __name__ == "__main__":
    unittest.main()
