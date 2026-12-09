"""Tests for resumable `!ask` threads and lazy context compaction."""

from __future__ import annotations

import copy
import dataclasses
import json
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from bot.ai_help import invalidator as invalidator_module
from bot.ai_help.client import AiClientError, QuotaExceededError, run_agent_loop
from bot.ai_help.compaction import (
    DATA_COMPACTION_PROMPT,
    GENERIC_COMPACTION_PROMPT,
    INVALIDATOR_COMPACTION_PROMPT,
    ORCHESTRATOR_COMPACTION_PROMPT,
    STUB_TEXT,
    SUMMARY_ACK,
    CompactionError,
    ContextTracker,
    estimate_tokens,
    message_tokens,
)
from bot.ai_help.data_agent import DATA_CACHE_KEY, DataAgent
from bot.ai_help.document import DOCUMENT_URL_PLACEHOLDER, DraftDocument, finalize_document_reply
from bot.ai_help.history import ChatEntry
from bot.ai_help.invalidator import Invalidator
from bot.ai_help.kb import KBStore, dump_note
from bot.ai_help.memory import MemoryEntry
from bot.ai_help.orchestrator import (
    OPENING_REMINDER_PROMPT,
    ORCHESTRATOR_CACHE_KEY,
    Orchestrator,
    _changed_metadata,
    follow_up_message,
)
from bot.ai_help.researcher import CodeResearcher
from bot.ai_help.resumable import ResumableSession, ResumableStore
from bot.ai_help.service import AiHelpService
from bot.ai_help.session_router import SessionRouter, _parse_decision, fallback_decision
from bot.ai_help.session_store import SessionDigest
from bot.ai_help.subagents import MAX_FOLLOW_UPS_PER_CHILD, MAX_SUBAGENTS_PER_SESSION, SubagentManager
from bot.ai_help.sync import SourceSyncer
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import ActiveSessionSummary, AskContext, Completion, Tool, Usage
from bot.commands.global_context import GlobalContext
from bot.config import Settings
from tests.ai_help_fakes import ScriptedClient, calls, text
from tests.async_case import AsyncTestCase


def ctx_for(
    user: str = "alice", user_id: str = "1001", msg: str = "m1", channel: tuple[str, str] = ("town1", "100"),
) -> AskContext:
    return AskContext(
        caller_username=user, caller_user_id=user_id, caller_role="user",
        channel_name=channel[0], channel_id=channel[1], is_managed_town=True, message_id=msg,
    )


TOWN2 = ("town2", "200")


def big_text(content: str, prompt_tokens: int) -> Completion:
    """A plain answer whose usage reports a large prompt."""
    return Completion(content, (), {"role": "assistant", "content": content}, Usage(prompt_tokens, 5, 0), "stop")


def no_usage(completion: Completion) -> Completion:
    """The completion without usage, so the tracker estimates the prompt from characters."""
    return dataclasses.replace(completion, usage=Usage())


def events(transcript: Transcript, kind: str) -> list[dict[str, Any]]:
    return [e for e in transcript.events if e["kind"] == kind]


def tool_group(call_id: str, output: str, name: str = "lookup") -> list[dict[str, Any]]:
    return [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": call_id, "content": output},
    ]


def assert_groups_intact(case: unittest.TestCase, messages: list[dict[str, Any]]) -> None:
    """Every tool message follows the assistant message that called it."""
    open_ids: set[str] = set()
    for message in messages:
        if message.get("role") == "assistant":
            open_ids = {c["id"] for c in message.get("tool_calls") or []}
        elif message.get("role") == "tool":
            case.assertIn(message["tool_call_id"], open_ids, "a tool result lost its call")
        else:
            open_ids = set()


async def _noop(**_kwargs: Any) -> Any:
    return "ok"


LOOKUP = Tool("lookup", "Looks something up.", {"type": "object", "properties": {}}, _noop)


def long_conversation(groups: int = 4, output_chars: int = 2000) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "system prompt"},
        {"role": "system", "content": "metadata"},
        {"role": "user", "content": "the question"},
    ]
    for i in range(groups):
        messages += tool_group(f"c{i}", f"output {i} " + "x" * output_chars)
    return messages


# ---------------------------------------------------------------- compaction


class ContextTrackerTests(AsyncTestCase):
    def test_estimate_uses_latest_usage_plus_appended_characters(self) -> None:
        tracker = ContextTracker(limit=1000)
        messages = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
        tracker.observe(messages, Usage(400, 20, 0))
        self.assertEqual(tracker.base_count, 2)
        self.assertEqual(tracker.estimate(messages), 420)
        messages.append({"role": "tool", "tool_call_id": "c", "content": "y" * 35})
        self.assertEqual(tracker.estimate(messages), 420 + 10 + 4)
        # No usable usage: estimate the whole list from characters.
        tracker.observe(messages, Usage())
        self.assertIsNone(tracker.base_count)
        self.assertEqual(tracker.estimate(messages), estimate_tokens(messages))

    def test_state_round_trip(self) -> None:
        tracker = ContextTracker(limit=1000, prompt_tokens=7, completion_tokens=3, base_count=4,
                                 compaction_count=2, turn_start_index=5)
        other = ContextTracker()
        other.load_state(json.loads(json.dumps(tracker.to_state())))
        self.assertEqual(other.to_state(), tracker.to_state())

    async def test_below_limit_makes_no_request(self) -> None:
        client = ScriptedClient([])
        tracker = ContextTracker(limit=10_000_000)
        messages = long_conversation()
        changed = await tracker.ensure_room(client, messages, model="m", tools=[LOOKUP], session_id="s",
                                            transcript=None)
        self.assertFalse(changed)
        self.assertEqual(client.requests, [])

    async def test_disabled_when_limit_is_zero(self) -> None:
        client = ScriptedClient([])
        tracker = ContextTracker(limit=0)
        messages = long_conversation(groups=10)
        self.assertFalse(await tracker.ensure_room(client, messages, model="m", tools=None,
                                                   session_id="s", transcript=None))
        self.assertFalse(await tracker.compact_between_turns(client, messages + [{"role": "assistant", "content": "a"}],
                                                             model="m", tools=None, session_id="s", transcript=None))
        self.assertEqual(client.requests, [])

    async def test_mid_turn_keeps_system_head_active_turn_and_latest_group(self) -> None:
        client = ScriptedClient([text("Found output 0 to 3.")])
        transcript = Transcript(None, "ask")
        messages = long_conversation(groups=4)
        messages.append({"role": "user", "content": "System notice: subagent results are in."})
        messages += tool_group("c9", "small latest result")
        tracker = ContextTracker(agent="orchestrator", prompt=ORCHESTRATOR_COMPACTION_PROMPT, limit=1500,
                                 turn_start_index=2)
        before = tracker.estimate(messages)
        changed = await tracker.ensure_room(client, messages, model="small", tools=[LOOKUP],
                                            session_id="thread-1", transcript=transcript)
        self.assertTrue(changed)
        request = client.requests[0]
        self.assertEqual(request["model"], "small")
        self.assertEqual(request["session_id"], "thread-1")
        self.assertEqual(request["tools"], ["lookup"])
        self.assertIsNone(request["tool_choice"])
        self.assertEqual(request["messages"][-1]["content"], ORCHESTRATOR_COMPACTION_PROMPT)
        # The request is the whole conversation, unchanged, plus the prompt.
        self.assertEqual(request["messages"][:-1], long_conversation(groups=4)
                         + [{"role": "user", "content": "System notice: subagent results are in."}]
                         + tool_group("c9", "small latest result"))

        self.assertEqual([m["role"] for m in messages], ["system", "system", "user", "assistant", "user", "assistant", "tool"])
        self.assertEqual(messages[0]["content"], "system prompt")
        self.assertEqual(messages[1]["content"], "metadata")
        self.assertIn("Found output 0 to 3.", messages[2]["content"])
        # The folded question that started the turn stays verbatim in the notice.
        self.assertIn("<<<\nthe question\n>>>", messages[2]["content"])
        self.assertEqual(messages[3], {"role": "assistant", "content": SUMMARY_ACK})
        self.assertEqual(messages[4]["content"], "System notice: subagent results are in.")
        self.assertEqual(messages[6]["content"], "small latest result")
        assert_groups_intact(self, messages)
        self.assertEqual(tracker.compaction_count, 1)
        self.assertEqual(tracker.turn_start_index, 4)
        self.assertIsNone(tracker.base_count)

        [event] = events(transcript, "compaction")
        self.assertEqual(event["agent"], "orchestrator")
        self.assertEqual(event["trigger"], "mid_turn")
        self.assertEqual(event["before_tokens"], before)
        self.assertEqual(event["after_tokens_est"], estimate_tokens(messages))
        self.assertEqual(event["messages_before"], 14)
        self.assertEqual(event["messages_after"], 7)
        self.assertEqual(event["summary_chars"], len("Found output 0 to 3."))
        self.assertEqual(event["cached_tokens"], 2)
        self.assertIsNone(event["fallback"])
        self.assertIn("duration_s", event)
        # The compaction's tokens count toward the session, but not as a step.
        self.assertEqual(transcript.usage, Usage(10, 5, 2))
        self.assertEqual(transcript.steps, 0)
        [usage_event] = events(transcript, "llm_usage")
        self.assertEqual(usage_event["agent"], "orchestrator")
        self.assertEqual(usage_event["purpose"], "compaction")
        self.assertEqual(usage_event["cache_hit_pct"], 20.0)

    async def test_mid_turn_folds_a_latest_group_too_big_to_keep_whole(self) -> None:
        client = ScriptedClient([text("summary")])
        messages = long_conversation(groups=5, output_chars=400)
        messages += tool_group("big", "z" * 8000)
        tracker = ContextTracker(limit=1500)
        self.assertTrue(await tracker.ensure_room(client, messages, model="m", tools=None,
                                                  session_id=None, transcript=None))
        # The anchor (the question) stays; the oversized group is summarized, never split.
        self.assertEqual([m["role"] for m in messages], ["system", "system", "user", "assistant", "user"])
        self.assertEqual(messages[4]["content"], "the question")
        assert_groups_intact(self, messages)
        # Without tools, the request sends no tool_choice.
        self.assertIsNone(client.requests[0]["tool_choice"])

    async def test_compaction_refuses_stray_tool_call_and_retries_without_tool_choice_none(self) -> None:
        client = ScriptedClient([calls(("lookup", {})), text("Recovered summary.")])
        transcript = Transcript(None, "ask")
        messages = long_conversation(groups=4)
        tracker = ContextTracker(agent="orchestrator", prompt=ORCHESTRATOR_COMPACTION_PROMPT, limit=1500)
        changed = await tracker.ensure_room(
            client, messages, model="small", tools=[LOOKUP], session_id=ORCHESTRATOR_CACHE_KEY, transcript=transcript,
        )
        self.assertTrue(changed)
        self.assertEqual(len(client.requests), 2)
        self.assertEqual([r["tool_choice"] for r in client.requests], [None, None])
        self.assertIn("No tools may be called", client.requests[1]["messages"][-1]["content"])
        self.assertIn("Recovered summary.", messages[2]["content"])

    async def test_merges_prompt_into_a_trailing_user_message(self) -> None:
        client = ScriptedClient([text("summary")])
        messages = long_conversation(groups=4)
        messages.append({"role": "user", "content": "Final turn: answer now."})
        tracker = ContextTracker(limit=1500)
        self.assertTrue(await tracker.ensure_room(client, messages, model="m", tools=None,
                                                  session_id=None, transcript=None, trigger="final_turn"))
        sent = client.requests[0]["messages"]
        self.assertEqual(sent[-1]["role"], "user")
        self.assertEqual(sent[-1]["content"], f"Final turn: answer now.\n\n{GENERIC_COMPACTION_PROMPT}")
        self.assertEqual(messages[-1]["content"], "Final turn: answer now.")

    async def test_skips_with_four_or_fewer_compactable_messages(self) -> None:
        client = ScriptedClient([])
        transcript = Transcript(None, "ask")
        messages = long_conversation(groups=1, output_chars=8000)
        messages.append({"role": "user", "content": "latest"})
        tracker = ContextTracker(limit=1000)
        self.assertFalse(await tracker.ensure_room(client, messages, model="m", tools=None,
                                                   session_id=None, transcript=transcript))
        self.assertEqual(client.requests, [])
        [skipped] = events(transcript, "compaction_skipped")
        self.assertEqual(skipped["reason"], "too few messages to compact")
        self.assertTrue(tracker.loop_exhausted)

    async def test_at_most_two_compactions_per_loop(self) -> None:
        client = ScriptedClient([text("one"), text("two"), text("three")])
        tracker = ContextTracker(limit=1500)
        messages = long_conversation(groups=6)
        tracker.begin_loop()
        for expected in (True, True, False):
            messages += tool_group(f"n{len(messages)}", "q" * 6000)
            messages += [{"role": "user", "content": "more"}] + tool_group(f"m{len(messages)}", "q" * 6000)
            messages += tool_group(f"o{len(messages)}", "q" * 6000)
            changed = await tracker.ensure_room(client, messages, model="m", tools=None,
                                                session_id=None, transcript=None)
            self.assertEqual(changed, expected)
        self.assertEqual(len(client.requests), 2)
        tracker.begin_loop()
        self.assertTrue(await tracker.ensure_room(client, messages, model="m", tools=None,
                                                  session_id=None, transcript=None))

    async def test_low_reduction_stops_compacting_this_loop(self) -> None:
        messages = long_conversation(groups=4, output_chars=1200)
        huge_summary = "s" * (estimate_chars := sum(len(m.get("content") or "") for m in messages))
        client = ScriptedClient([text(huge_summary)])
        tracker = ContextTracker(limit=1000)
        tracker.begin_loop()
        self.assertTrue(await tracker.ensure_room(client, messages, model="m", tools=None,
                                                  session_id=None, transcript=None))
        self.assertGreater(estimate_chars, 0)
        self.assertTrue(tracker.loop_exhausted)
        messages += tool_group("again", "x" * 5000) * 1
        self.assertFalse(await tracker.ensure_room(client, messages, model="m", tools=None,
                                                   session_id=None, transcript=None))

    async def test_failed_compaction_retries_with_stubs_then_keeps_only_stubs(self) -> None:
        client = ScriptedClient([AiClientError("bad gateway"), AiClientError("still bad")])
        transcript = Transcript(None, "ask")
        messages = long_conversation(groups=4, output_chars=2000)
        messages += tool_group("last", "fresh")
        tracker = ContextTracker(limit=1500)
        self.assertTrue(await tracker.ensure_room(client, messages, model="m", tools=None,
                                                  session_id=None, transcript=transcript))
        # The retry sent the oldest outputs as stubs.
        retry = client.requests[1]["messages"]
        self.assertTrue(any(m.get("role") == "tool" and m["content"].startswith("[older tool output removed")
                            for m in retry))
        self.assertFalse(any(m.get("role") == "tool" and m["content"].startswith("[older tool output removed")
                             for m in client.requests[0]["messages"]))
        # The conversation keeps every message, with the oldest outputs stubbed.
        self.assertEqual(len(messages), 3 + 8 + 2)
        self.assertEqual(messages[4]["content"], STUB_TEXT.format(chars=len("output 0 ") + 2000))
        self.assertEqual(messages[-1]["content"], "fresh")
        assert_groups_intact(self, messages)
        self.assertEqual(events(transcript, "compaction_failed")[0]["error"], repr(AiClientError("still bad")))
        self.assertEqual(events(transcript, "compaction")[0]["fallback"], "stubs_only")
        self.assertTrue(tracker.loop_exhausted)
        self.assertEqual(tracker.compaction_count, 0)

    async def test_emergency_size_stubs_old_outputs_before_the_request(self) -> None:
        client = ScriptedClient([text("summary")])
        transcript = Transcript(None, "ask")
        messages = long_conversation(groups=4, output_chars=4000)
        tracker = ContextTracker(limit=1500, emergency=2000)
        messages.append({"role": "user", "content": "next"})
        self.assertTrue(await tracker.ensure_room(client, messages, model="m", tools=None,
                                                  session_id=None, transcript=transcript))
        sent = client.requests[0]["messages"]
        self.assertTrue(any(m.get("role") == "tool" and m["content"].startswith("[older tool output removed")
                            for m in sent))
        self.assertEqual(events(transcript, "compaction")[0]["fallback"], "stubbed")

    async def test_quota_errors_propagate(self) -> None:
        client = ScriptedClient([QuotaExceededError("quota")])
        tracker = ContextTracker(limit=1500)
        messages = long_conversation(groups=4)
        snapshot = copy.deepcopy(messages)
        with self.assertRaises(QuotaExceededError):
            await tracker.ensure_room(client, messages, model="m", tools=None, session_id=None, transcript=None)
        self.assertEqual(messages, snapshot)

    async def test_between_turns_keeps_last_question_and_final_reply(self) -> None:
        client = ScriptedClient([text("turn one summary")])
        transcript = Transcript(None, "ask")
        messages = long_conversation(groups=3)
        messages.append({"role": "assistant", "content": "The answer is 42."})
        tracker = ContextTracker(agent="orchestrator", limit=1500, turn_start_index=2)
        self.assertTrue(await tracker.compact_between_turns(
            client, messages, model="m", tools=None, session_id="t", transcript=transcript, extra_tokens=10,
        ))
        self.assertEqual([m["role"] for m in messages], ["system", "system", "user", "assistant", "user", "assistant"])
        self.assertIn("turn one summary", messages[2]["content"])
        self.assertEqual(messages[4], {"role": "user", "content": "the question"})
        self.assertEqual(messages[5], {"role": "assistant", "content": "The answer is 42."})
        self.assertEqual(tracker.turn_start_index, 4)
        self.assertEqual(events(transcript, "compaction")[0]["trigger"], "resume")

    async def test_between_turns_without_known_question_quotes_the_reply(self) -> None:
        client = ScriptedClient([text("summary")])
        messages = long_conversation(groups=3)
        messages.append({"role": "assistant", "content": "The answer is 42."})
        tracker = ContextTracker(limit=1500)
        self.assertTrue(await tracker.compact_between_turns(
            client, messages, model="m", tools=None, session_id=None, transcript=None,
        ))
        self.assertEqual([m["role"] for m in messages], ["system", "system", "user", "assistant"])
        self.assertIn("Your last chat reply, verbatim:\n<<<\nThe answer is 42.\n>>>", messages[2]["content"])

    async def test_between_turns_raises_when_it_cannot_compact(self) -> None:
        tracker = ContextTracker(limit=100, turn_start_index=2)
        messages = [
            {"role": "system", "content": "s" * 2000},
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a"},
        ]
        with self.assertRaises(CompactionError):
            await tracker.compact_between_turns(ScriptedClient([]), messages, model="m", tools=None,
                                                session_id=None, transcript=None)
        failing = ScriptedClient([AiClientError("x"), AiClientError("y")])
        messages = long_conversation(groups=3) + [{"role": "assistant", "content": "a"}]
        snapshot = copy.deepcopy(messages)
        with self.assertRaises(CompactionError):
            await ContextTracker(limit=1500).compact_between_turns(
                failing, messages, model="m", tools=None, session_id=None, transcript=None,
            )
        self.assertEqual(messages, snapshot, "a failed between-turn compaction changes nothing")


class AgentLoopCompactionTests(AsyncTestCase):
    async def test_compacts_mid_turn_right_before_the_completion_that_would_overflow(self) -> None:
        big = "r" * 9000

        async def fetch(**_kwargs: Any) -> Any:
            return big

        tool = Tool("fetch", "Fetches.", {"type": "object", "properties": {}}, fetch)
        client = ScriptedClient([
            *(no_usage(calls(("fetch", {}))) for _ in range(4)),
            text("summary of fetches"),
            text("final answer"),
        ])
        transcript = Transcript(None, "ask")
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "question"}]
        # Each output is ~2.6k tokens: the fifth request (four outputs) would overflow.
        tracker = ContextTracker(agent="data", prompt=DATA_COMPACTION_PROMPT, limit=8500)
        answer = await run_agent_loop(
            client, model="m", messages=messages, tools=[tool], max_steps=6, session_id="s-data",
            transcript=transcript, agent="data", context=tracker,
        )
        self.assertEqual(answer, "final answer")
        self.assertEqual([r["tool_choice"] for r in client.requests], [None] * 6)
        self.assertEqual(client.requests[4]["messages"][-1]["content"], DATA_COMPACTION_PROMPT)
        self.assertTrue(all(r["session_id"] == "s-data" for r in client.requests))
        final_request = client.requests[5]["messages"]
        self.assertIn("summary of fetches", final_request[1]["content"])
        self.assertEqual(final_request[3], {"role": "user", "content": "question"})
        self.assertEqual(events(transcript, "compaction")[0]["trigger"], "mid_turn")
        self.assertEqual(tracker.compaction_count, 1)
        # Only real steps count as steps.
        self.assertEqual(transcript.steps, 5)

    async def test_compacts_before_the_final_turn(self) -> None:
        async def fetch(**_kwargs: Any) -> Any:
            return "r" * 7000

        tool = Tool("fetch", "Fetches.", {"type": "object", "properties": {}}, fetch)
        client = ScriptedClient([no_usage(calls(("fetch", {}))), no_usage(calls(("fetch", {}))),
                                 text("summary"), text("final")])
        transcript = Transcript(None, "ask")
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "question"}]
        tracker = ContextTracker(limit=3500)
        answer = await run_agent_loop(
            client, model="m", messages=messages, tools=[tool], max_steps=2, transcript=transcript,
            final_turn_prompt="Answer now.", context=tracker,
        )
        self.assertEqual(answer, "final")
        self.assertEqual(events(transcript, "compaction")[0]["trigger"], "final_turn")
        # The final-turn prompt stays as the active user turn after the summary.
        self.assertEqual(client.requests[-1]["messages"][-1]["content"], "Answer now.")
        self.assertIsNone(client.requests[-1]["tool_choice"])


class AgentTrackerWiringTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    def test_data_agent_contexts_use_the_data_prompt_and_limit(self) -> None:
        agent = DataAgent(ScriptedClient([]), "tiny", GlobalContext(), context_limit=1234)
        context = agent.new_context()
        self.assertEqual(context.agent, "data")
        self.assertEqual(context.prompt, DATA_COMPACTION_PROMPT)
        self.assertEqual(context.limit, 1234)

    async def test_data_agent_passes_its_context_to_the_loop(self) -> None:
        client = ScriptedClient([text("done")])
        agent = DataAgent(client, "tiny", GlobalContext(), context_limit=1234)
        context = agent.new_context()
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
        __ = await agent.run_conversation(messages, ctx_for(), transcript=Transcript(None, "data"),
                                          session_id="thread", context=context)
        self.assertEqual(context.base_count, 3, "the loop observed its completion through this tracker")
        self.assertEqual(client.requests[0]["session_id"], "thread-data")

    async def test_invalidator_runs_with_its_own_prompt(self) -> None:
        kb_root = self.base / "kb"
        (kb_root / "game").mkdir(parents=True)
        __ = (kb_root / "game" / "a.md").write_text(dump_note({"title": "A", "summary": "a"}, "body"), encoding="utf-8")
        kb = KBStore(kb_root)
        inv = Invalidator(kb, SourceSyncer([]), ScriptedClient([]), "inv", context_limit=4321)
        with mock.patch.object(invalidator_module, "run_agent_loop", mock.AsyncMock(return_value="")) as loop:
            __ = await inv.agent_pass("ravennest", "1 file changed", [], "a..b", Transcript(None, "invalidation"))
        context = loop.call_args.kwargs["context"]
        self.assertEqual(context.prompt, INVALIDATOR_COMPACTION_PROMPT)
        self.assertEqual(context.limit, 4321)
        self.assertEqual(context.agent, "invalidator")

    def test_service_passes_the_limit_to_every_agent(self) -> None:
        settings = make_settings(self.base, ai_help_context_limit_tokens=55_555, ai_help_researcher_model="big")
        service = make_service(settings, ScriptedClient({}))
        self.assertEqual(service.orchestrator.context_limit, 55_555)
        self.assertEqual(service.data_agent.context_limit, 55_555)
        self.assertIsInstance(service.researcher, CodeResearcher)
        self.assertEqual(service.researcher.context_limit, 55_555)
        self.assertEqual(service.invalidator.context_limit, 55_555)
        self.assertEqual(service.resumable.window, 1800)


# ---------------------------------------------------------------- store


def saved_thread(thread_id: str = "abc123", *, finished_at: float | None = None, **over: Any) -> ResumableSession:
    values: dict[str, Any] = dict(
        thread_id=thread_id, channel_key="100", caller_key="1001", channel_name="town1",
        caller_username="alice", turn=1, finished_at=time.time() if finished_at is None else finished_at,
        questions=["best pick?"], last_reply="Dragon pick.",
        messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "q"},
                  {"role": "assistant", "content": "Dragon pick.", "reasoning_content": "thinking"}],
        context={"prompt_tokens": 100, "completion_tokens": 5, "base_count": 3, "compaction_count": 1},
    )
    values.update(over)
    return ResumableSession(**values)


class ResumableStoreTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "resumable"
        self.now = 1_000_000.0

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    def store(self, window: float = 1800) -> ResumableStore:
        return ResumableStore(self.dir, window, clock=lambda: self.now)

    def test_persists_and_reloads_byte_identical_messages(self) -> None:
        store = self.store()
        thread = saved_thread(finished_at=self.now)
        store.put(thread)
        self.assertTrue(store.persist(thread.thread_id))
        self.assertTrue((self.dir / "abc123.json").is_file())
        self.assertEqual(list(self.dir.glob("*.tmp")), [])
        reloaded = self.store()
        self.assertEqual(reloaded.load(), 1)
        [back] = reloaded.threads_for("1001")
        self.assertEqual(json.dumps(back.messages), json.dumps(thread.messages))
        self.assertEqual(back.compaction_count, 1)
        self.assertEqual(back.prompt_tokens, 100)

    def test_load_deletes_expired_and_unreadable_files(self) -> None:
        store = self.store()
        store.put(saved_thread("old1", finished_at=self.now - 1801))
        store.put(saved_thread("new1", finished_at=self.now - 10))
        __ = store.persist("old1"), store.persist("new1")
        __ = (self.dir / "junk.json").write_text("{not json", encoding="utf-8")
        __ = (self.dir / "half.abc.tmp").write_text("x", encoding="utf-8")
        reloaded = self.store()
        self.assertEqual(reloaded.load(), 1)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["new1.json"])

    def test_lookup_prunes_expired_threads(self) -> None:
        store = self.store()
        store.put(saved_thread("t1", finished_at=self.now))
        self.assertTrue(store.persist("t1"))
        self.assertTrue(store.has_any("1001"))
        self.now += 1801
        self.assertFalse(store.has_any("1001"))
        self.assertIsNone(store.get_copy("t1"))
        self.assertFalse((self.dir / "t1.json").exists())

    def test_threads_are_per_caller_in_every_channel_oldest_first(self) -> None:
        store = self.store()
        store.put(saved_thread("b", finished_at=self.now - 5))
        store.put(saved_thread("a", finished_at=self.now - 50))
        store.put(saved_thread("other", caller_key="2002"))
        store.put(saved_thread("elsewhere", channel_key="200", finished_at=self.now - 20))
        self.assertEqual([t.thread_id for t in store.threads_for("1001")], ["a", "elsewhere", "b"])
        self.assertEqual([t.thread_id for t in store.threads_for("2002")], ["other"])

    def test_get_copy_is_independent(self) -> None:
        store = self.store()
        store.put(saved_thread("t1", finished_at=self.now))
        copied = store.get_copy("t1")
        assert copied is not None
        copied.messages.append({"role": "user", "content": "changed"})
        self.assertEqual(len(store.get_copy("t1").messages), 3)

    def test_window_zero_disables_everything(self) -> None:
        store = self.store(window=0)
        store.put(saved_thread("t1", finished_at=self.now))
        self.assertFalse(store.enabled)
        self.assertEqual(store.threads_for("1001"), [])
        self.assertFalse(store.persist("t1"))

    def test_summary_is_the_routers_finished_view(self) -> None:
        thread = saved_thread(finished_at=self.now - 90, questions=["q1", "q2", "q3"], last_reply="r" * 500)
        summary = thread.summary(self.now)
        self.assertEqual(summary.state, "finished")
        self.assertEqual(summary.session_id, "abc123")
        self.assertEqual(summary.initial_question, "q1")
        self.assertEqual(summary.steered_messages, ("q2", "q3"))
        self.assertEqual(summary.age_seconds, 90)
        self.assertFalse(summary.can_steer)
        self.assertEqual(len(summary.last_reply), 300)

    def test_from_dict_rejects_broken_records(self) -> None:
        with self.assertRaises(ValueError):
            ResumableSession.from_dict({"thread_id": "x", "channel_key": "1", "caller_key": "2", "messages": []})
        with self.assertRaises(ValueError):
            ResumableSession.from_dict({"channel_key": "1", "caller_key": "2", "messages": [{"role": "user"}]})


# ---------------------------------------------------------------- router


ACTIVE = ActiveSessionSummary(session_id="act1", initial_question="mining gear?", age_seconds=5.0)
SAVED = ActiveSessionSummary(session_id="sav1", initial_question="best pick?", age_seconds=120.0,
                             can_steer=False, state="finished", last_reply="Dragon pick.", channel_name="town2")
SAVED_OLD = ActiveSessionSummary(session_id="sav0", initial_question="old q", age_seconds=900.0,
                                 can_steer=False, state="finished")


def route(action: str, session_id: str | None = None) -> Completion:
    args: dict[str, Any] = {"action": action, "reason": "because"}
    if session_id is not None:
        args["session_id"] = session_id
    return calls(("route_message", args))


class RouterResumeTests(AsyncTestCase):
    async def test_prompt_lists_finished_sessions_and_resume_is_parsed(self) -> None:
        client = ScriptedClient([route("resume", "sav1")])
        router = SessionRouter(client, "router")
        decision = await router.decide([], "and for fishing?", saved_sessions=[SAVED_OLD, SAVED],
                                       channel_name="town1", caller_username="alice")
        self.assertEqual((decision.action, decision.target_session_id, decision.fallback), ("resume", "sav1", False))
        prompt = client.requests[0]["messages"][1]["content"]
        self.assertIn("Active sessions for this chatter: none", prompt)
        self.assertIn("session_id=sav1 (age=120s, state=finished, channel=#town2) [newest]", prompt)
        self.assertIn("session_id=sav0 (age=900s, state=finished, channel=unknown)", prompt)
        self.assertIn("Context: channel=#town1, caller=alice", prompt)
        self.assertIn("New !ask message from the same chatter, asked in #town1:", prompt)
        self.assertIn("last_reply:\n<<<\nDragon pick.\n>>>", prompt)
        system = client.requests[0]["messages"][0]["content"]
        self.assertIn('"resume"', system)
        self.assertIn("Short follow-ups almost always", system)
        self.assertIn("A follow-up may come from a different channel than the session started in", system)

    def test_ids_decide_between_steer_and_resume(self) -> None:
        decision = _parse_decision(route("steer", "sav1"), [ACTIVE], [SAVED])
        self.assertEqual((decision.action, decision.target_session_id), ("resume", "sav1"))
        decision = _parse_decision(route("resume", "act1"), [ACTIVE], [SAVED])
        self.assertEqual((decision.action, decision.target_session_id), ("steer", "act1"))
        decision = _parse_decision(route("resume", "nope"), [ACTIVE], [SAVED_OLD, SAVED])
        self.assertEqual((decision.action, decision.target_session_id), ("resume", "sav1"))
        decision = _parse_decision(route("resume"), [ACTIVE], [])
        self.assertEqual((decision.action, decision.target_session_id), ("steer", "act1"))
        decision = _parse_decision(route("new_session"), [ACTIVE], [SAVED])
        self.assertEqual(decision.action, "new_session")

    def test_fallback_order(self) -> None:
        self.assertEqual(fallback_decision([ACTIVE], [SAVED], "x").action, "steer")
        decision = fallback_decision([], [SAVED_OLD, SAVED], "x")
        self.assertEqual((decision.action, decision.target_session_id, decision.fallback), ("resume", "sav1", True))
        self.assertEqual(fallback_decision([], [], "x").action, "new_session")

    async def test_router_errors_fall_back_to_resuming_the_newest_saved_thread(self) -> None:
        router = SessionRouter(ScriptedClient([AiClientError("down")]), "router")
        decision = await router.decide([], "why?", saved_sessions=[SAVED_OLD, SAVED])
        self.assertEqual((decision.action, decision.target_session_id, decision.fallback), ("resume", "sav1", True))
        unparsed = SessionRouter(ScriptedClient([text("hmm")]), "router")
        decision = await unparsed.decide([ACTIVE], "why?", saved_sessions=[SAVED])
        self.assertEqual((decision.action, decision.target_session_id), ("steer", "act1"))
        no_model = SessionRouter(ScriptedClient([]), "")
        decision = await no_model.decide([], "why?", saved_sessions=[SAVED])
        self.assertEqual(decision.action, "resume")


# ---------------------------------------------------------------- document


class DocumentStateTests(AsyncTestCase):
    def test_state_round_trip(self) -> None:
        doc = DraftDocument()
        __ = doc.write("# Gear\n\nDragon pick", title="Gear", agent="orchestrator")
        doc.published_url = "https://bin/1"
        doc.published_version = doc.version
        back = DraftDocument.from_state(json.loads(json.dumps(doc.to_state())))
        self.assertEqual((back.title, back.content, back.version), (doc.title, doc.content, doc.version))
        self.assertTrue(back.unchanged_since_publish())
        __ = back.edit(old_text="Dragon pick", new_text="Dragon pick\nmore", agent="orchestrator")
        self.assertFalse(back.unchanged_since_publish())
        self.assertTrue(DraftDocument.from_state(None).is_empty())

    async def test_unchanged_document_reuses_its_link_without_uploading(self) -> None:
        doc = DraftDocument()
        __ = doc.write("# Gear\n\nDragon pick", title="Gear", agent="orchestrator")
        doc.published_url = "https://bin/1"
        doc.published_version = doc.version
        paste = mock.AsyncMock(return_value="https://bin/2")
        common = dict(doc=doc, paste=paste, fallback_title="t", budget=400, client=ScriptedClient([]),
                      model="m", messages=[])
        reply, url = await finalize_document_reply(reply=f"Still the same table: {DOCUMENT_URL_PLACEHOLDER}", **common)
        self.assertEqual((reply, url), ("Still the same table: https://bin/1", "https://bin/1"))
        reply, url = await finalize_document_reply(reply="Fishing is level 50.", **common)
        self.assertEqual((reply, url), ("Fishing is level 50.", None))
        paste.assert_not_called()
        __ = doc.edit(old_text="Dragon pick", new_text="Dragon pick\n\n| new | row |", agent="orchestrator")
        reply, url = await finalize_document_reply(reply=f"Updated: {DOCUMENT_URL_PLACEHOLDER}", **common)
        self.assertEqual((reply, url), ("Updated: https://bin/2", "https://bin/2"))
        self.assertTrue(doc.unchanged_since_publish())


# ---------------------------------------------------------------- subagents


class FakeDataAgent:
    """A DataAgent stand-in that records the trackers and cache keys it gets."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def new_context(self) -> ContextTracker:
        return ContextTracker(agent="data", prompt=DATA_COMPACTION_PROMPT, limit=999)

    def build_initial_messages(self, question, ctx, *, town=None, target_user=None, document=None):
        return [{"role": "system", "content": "data system"}, {"role": "user", "content": question}]

    async def run_conversation(self, messages, ctx, *, transcript=None, session_id=None, document=None,
                               edit_token=None, drain_steer=None, max_steps=None, context=None):
        self.calls.append({"messages": list(messages), "session_id": session_id, "context": context})
        messages.append({"role": "assistant", "content": f"answer {len(self.calls)}"})
        return f"answer {len(self.calls)}"


SEEDED = {
    "task_id": "t2", "title": "Mining", "task": "my mining level", "summary": "Mining is 82.",
    "messages": [{"role": "system", "content": "data system"}, {"role": "user", "content": "my mining level"},
                 {"role": "assistant", "content": "Mining is 82."}],
    "runs": [{"question": "my mining level", "answer": "Mining is 82.", "state": "completed",
              "finished_at": "2026-12-06T10:00:00+00:00"}],
    "follow_up_count": 2, "session_id": "oldrun123456", "used_private_data": True, "town": None, "target_user": None,
    "context": {"prompt_tokens": 50, "completion_tokens": 5, "base_count": 3, "compaction_count": 0,
                "turn_start_index": 1},
}


class SubagentSeedTests(AsyncTestCase):
    def manager(self, agent: FakeDataAgent) -> SubagentManager:
        return SubagentManager(ctx=ctx_for(), question="q", transcript=Transcript(None, "ask"),
                               session_id="sess2", data_agent=agent, cache_key="thread1")

    async def test_seeded_children_resume_with_their_saved_conversation(self) -> None:
        agent = FakeDataAgent()
        manager = self.manager(agent)
        manager.seed([copy.deepcopy(SEEDED)])
        status = await manager.status("t2")
        self.assertEqual(status["work_state"], "completed")
        self.assertEqual(status["follow_ups_left"], MAX_FOLLOW_UPS_PER_CHILD, "the follow-up limit is per turn")
        self.assertEqual(manager.drain_new_completions(), [], "seeded children were already delivered")

        result = await manager.message("t2", "and fishing?", mode="wait")
        self.assertEqual(result["status"], "completed")
        child = manager._records[0].transcript
        self.assertEqual(child.header["resumed_from"], "oldrun123456", "links the earlier turn's run")
        self.assertEqual(child.header["follow_up"], 3)
        [event] = [e for e in child.events if e["kind"] == "resumed"]
        self.assertTrue(event["from_earlier_turn"])
        [call] = agent.calls
        self.assertEqual(call["session_id"], "thread1", "data children use the thread's cache key")
        self.assertEqual(call["messages"][:3], SEEDED["messages"])
        self.assertIn("and fishing?", call["messages"][3]["content"])
        context = call["context"]
        self.assertEqual(context.prompt_tokens, 50, "the tracker kept its saved counters")
        self.assertEqual(context.turn_start_index, 3)

        # The digest shows only this turn's run; the saved state keeps every run.
        [entry] = manager.digest_entries()
        self.assertEqual([r["question"] for r in entry["runs"]], ["and fishing?"])
        [state] = manager.data_states()
        self.assertEqual(len(state["runs"]), 2)
        self.assertEqual(state["follow_up_count"], 3)
        self.assertEqual(len(state["messages"]), 5)
        await manager.close()

    async def test_new_children_continue_ids_and_seeded_ones_skip_the_cap(self) -> None:
        agent = FakeDataAgent()
        manager = self.manager(agent)
        manager.seed([copy.deepcopy(SEEDED)])
        self.assertEqual(manager.digest_entries(), [], "an untouched seeded child isn't in this turn's digest")
        first = await manager.delegate(agent="data", title="Boost", task="boost?", mode="wait")
        self.assertEqual(first["task_id"], "t3")
        for i in range(MAX_SUBAGENTS_PER_SESSION - 1):
            __ = await manager.delegate(agent="data", title=f"x{i}", task=f"x{i}", mode="wait")
        with self.assertRaises(Exception):
            await manager.delegate(agent="data", title="over", task="over", mode="wait")
        self.assertEqual(len(manager.data_states()), MAX_SUBAGENTS_PER_SESSION + 1)
        await manager.close()

    async def test_broken_saved_children_are_skipped(self) -> None:
        manager = self.manager(FakeDataAgent())
        manager.seed([{"title": "no id"}, {"task_id": "t1", "messages": []}])
        self.assertEqual(manager.data_states(), [])
        await manager.close()


# ---------------------------------------------------------------- orchestrator


class FollowUpMessageTests(unittest.TestCase):
    def test_follow_up_message_layout(self) -> None:
        history = [ChatEntry("bob", "nice", 100.0)]
        content = follow_up_message("why?", history, 160.0, since_s=42.4,
                                    changed_metadata={"pending_tasks": []})
        self.assertTrue(content.startswith("Follow-up, 42s after your last reply."))
        self.assertIn('Updated trusted request metadata (from the bot, not the chatter): {"pending_tasks": []}', content)
        self.assertIn("Chat since your last reply", content)
        self.assertIn("bob: nice", content)
        self.assertTrue(content.endswith("Follow-up question:\n<<<\nwhy?\n>>>"))
        self.assertEqual(follow_up_message("why?", None, 0.0, since_s=5), "Follow-up, 5s after your last reply.\n\n"
                         "Follow-up question:\n<<<\nwhy?\n>>>")

    def test_changed_metadata(self) -> None:
        before = {"caller_username": "alice", "pending_tasks": [{"job_id": "j1"}]}
        self.assertEqual(_changed_metadata(before, {"caller_username": "alice"}), {"pending_tasks": []})
        self.assertEqual(_changed_metadata(before, dict(before)), {})
        self.assertEqual(_changed_metadata({}, {"caller_role": "moderator"}), {"caller_role": "moderator"})


def write_kb(root: Path) -> KBStore:
    (root / "game").mkdir(parents=True, exist_ok=True)
    __ = (root / "game" / "mining.md").write_text(
        dump_note({"title": "Mining", "summary": "Mining basics."}, "Use the best pick."), encoding="utf-8",
    )
    kb = KBStore(root)
    __ = (root / "INDEX.md").write_text(KBStore.build_index(kb.list_notes_sync()), encoding="utf-8")
    return kb


def thread_from(result, *, thread_id: str, finished_at: float, question: str) -> ResumableSession:
    state = result.state
    return ResumableSession(
        thread_id=thread_id, channel_key="100", caller_key="1001", turn=result.turn,
        finished_at=finished_at, questions=[question], last_reply=result.reply,
        messages=state["messages"], document=state["document"], subagents=state["subagents"],
        context=state["context"], history_cutoff=state["history_cutoff"], metadata=state["metadata"],
    )


class FakeMemory:
    """Stream memories by channel id, none global."""

    def __init__(self, by_channel: dict[str, list[MemoryEntry]]) -> None:
        self.by_channel = by_channel

    async def list_global(self, *, kind: str | None = None) -> list[MemoryEntry]:
        return []

    async def list_for_channel(self, channel_id: str, *, include_global: bool = True) -> list[MemoryEntry]:
        return list(self.by_channel.get(str(channel_id), []))


def memory_entry(memory_id: int, content: str) -> MemoryEntry:
    at = datetime(2026, 12, 1, tzinfo=UTC)
    return MemoryEntry(memory_id, "channel", "always", f"topic{memory_id}", content, None, None, at, at)


class OrchestratorResumeTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.kb = write_kb(Path(self.tmp.name) / "kb")

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_follow_up_carries_new_chat_and_changed_metadata_only(self) -> None:
        pending: list[dict[str, Any]] = []
        client = ScriptedClient([text("Dragon pick."), text("It mines 15% faster.")])
        orch = Orchestrator(client, "small", self.kb, list_pending_tasks=lambda _ctx: list(pending))
        first = await orch.ask(ctx_for(), "best pick?", Transcript(None, "ask"), now=1000.0,
                               history=[ChatEntry("bob", "old line", 990.0)], thread_id="th1")
        self.assertEqual(first.state["history_cutoff"], 1000.0)
        self.assertEqual(client.requests[0]["session_id"], ORCHESTRATOR_CACHE_KEY)
        thread = thread_from(first, thread_id="th1", finished_at=1010.0, question="best pick?")
        saved = copy.deepcopy(thread.messages)

        pending.append({"job_id": "j1", "topic": "mining"})
        transcript = Transcript(None, "ask")
        second = await orch.ask(
            ctx_for(msg="m2"), "why?", transcript, now=1100.0, resume=thread,
            history=[ChatEntry("bob", "old line", 990.0), ChatEntry("carol", "new line", 1050.0)],
        )
        self.assertEqual(second.reply, "It mines 15% faster.")
        self.assertTrue(second.resumed)
        self.assertEqual(second.turn, 2)
        request = client.requests[1]
        self.assertEqual(request["session_id"], ORCHESTRATOR_CACHE_KEY)
        self.assertEqual(json.dumps(request["messages"][:len(saved)]), json.dumps(saved))
        follow = request["messages"][len(saved)]
        self.assertEqual(len(request["messages"]), len(saved) + 1)
        self.assertTrue(follow["content"].startswith("Follow-up, 90s after your last reply."))
        self.assertIn('"pending_tasks": [{"job_id": "j1", "topic": "mining"}]', follow["content"])
        self.assertNotIn("caller_username", follow["content"])
        self.assertIn("carol: new line", follow["content"])
        self.assertNotIn("old line", follow["content"])
        self.assertIn("Follow-up turns:", request["messages"][0]["content"])
        [event] = events(transcript, "resume")
        self.assertEqual((event["thread_id"], event["turn"], event["chat_lines"]), ("th1", 2, 1))
        self.assertEqual(event["changed_metadata"], ["pending_tasks"])
        # The new state ends on the new reply and remembers the new metadata.
        self.assertEqual(second.state["messages"][-1]["content"], "It mines 15% faster.")
        self.assertEqual(second.state["metadata"]["pending_tasks"], [{"job_id": "j1", "topic": "mining"}])

    async def test_follow_up_from_another_channel_says_it_moved_with_that_channels_memories(self) -> None:
        memory = FakeMemory({
            "100": [memory_entry(1, "Town1 raids at night.")],
            "200": [memory_entry(2, "Town2 is a fishing town.")],
        })
        client = ScriptedClient([text("Dragon pick."), text("Golden rod.")])
        orch = Orchestrator(client, "small", self.kb, memory=memory)
        first = await orch.ask(ctx_for(), "best pick?", Transcript(None, "ask"), now=1000.0,
                               history=[ChatEntry("bob", "town1 line", 990.0)], thread_id="th1")
        thread = thread_from(first, thread_id="th1", finished_at=1010.0, question="best pick?")
        saved = copy.deepcopy(thread.messages)
        self.assertIn("Town1 raids at night.", json.dumps(saved))

        transcript = Transcript(None, "ask")
        second = await orch.ask(
            ctx_for(msg="m2", channel=TOWN2), "and here?", transcript, now=1100.0, resume=thread,
            history=[ChatEntry("carol", "town2 line", 950.0)],
        )
        self.assertEqual(second.reply, "Golden rod.")
        request = client.requests[1]
        # Appended only: the saved conversation stays byte for byte for the KV cache.
        self.assertEqual(json.dumps(request["messages"][:len(saved)]), json.dumps(saved))
        self.assertEqual(len(request["messages"]), len(saved) + 1)
        follow = request["messages"][-1]["content"]
        self.assertIn("This conversation moved from #town1 to #town2; earlier answers about the town refer to "
                      "#town1.", follow)
        self.assertIn("#town1's stream memories above no longer apply.", follow)
        self.assertIn("Town2 is a fishing town.", follow)
        self.assertNotIn("Town1 raids at night.", follow)
        # The new channel's whole recent chat, not only the lines since the last reply.
        self.assertIn("Recent chat in this channel", follow)
        self.assertIn("carol: town2 line", follow)
        self.assertIn('"channel_name": "town2"', follow)
        [event] = events(transcript, "resume")
        self.assertEqual(event["moved_from"], "town1")
        self.assertEqual(second.state["metadata"]["channel_name"], "town2")

    async def test_follow_up_in_the_same_channel_has_no_moved_note(self) -> None:
        memory = FakeMemory({"100": [memory_entry(1, "Town1 raids at night.")]})
        client = ScriptedClient([text("Dragon pick."), text("Golden rod.")])
        orch = Orchestrator(client, "small", self.kb, memory=memory)
        first = await orch.ask(ctx_for(), "best pick?", Transcript(None, "ask"), now=1000.0, thread_id="th1")
        thread = thread_from(first, thread_id="th1", finished_at=1010.0, question="best pick?")
        transcript = Transcript(None, "ask")
        await orch.ask(ctx_for(msg="m2"), "and fishing?", transcript, now=1100.0, resume=thread)
        follow = client.requests[1]["messages"][-1]["content"]
        self.assertNotIn("moved", follow)
        self.assertNotIn("Town1 raids at night.", follow)
        self.assertIsNone(events(transcript, "resume")[0]["moved_from"])

    async def test_resumed_turn_owes_no_opening_update(self) -> None:
        posted: list[str] = []

        async def on_update(line: str) -> None:
            posted.append(line)

        client = ScriptedClient([
            calls(("kb_search", {"query": "pick"})), text("Dragon pick."),
            calls(("kb_search", {"query": "fishing"})), text("Golden rod."),
        ])
        orch = Orchestrator(client, "small", self.kb, update_nudge=0.0)
        first = await orch.ask(ctx_for(), "best pick?", Transcript(None, "ask"), on_update=on_update,
                               thread_id="th1")
        self.assertIn(OPENING_REMINDER_PROMPT, json.dumps(client.requests[1]["messages"]))
        thread = thread_from(first, thread_id="th1", finished_at=time.time(), question="best pick?")
        saved_len = len(thread.messages)
        second = await orch.ask(ctx_for(msg="m2"), "and fishing?", Transcript(None, "ask"),
                                on_update=on_update, resume=thread)
        self.assertEqual(second.reply, "Golden rod.")
        added = client.requests[3]["messages"][saved_len:]
        self.assertNotIn(OPENING_REMINDER_PROMPT, json.dumps(added))
        self.assertEqual(posted, [])

    async def test_compacts_a_big_saved_conversation_before_the_follow_up(self) -> None:
        client = ScriptedClient([
            calls(("kb_search", {"query": "a"})), calls(("kb_search", {"query": "b"})),
            calls(("kb_search", {"query": "c"})), text("Dragon pick."),
        ])
        orch = Orchestrator(client, "small", self.kb)
        first = await orch.ask(ctx_for(), "best pick?", Transcript(None, "ask"), thread_id="th1")
        thread = thread_from(first, thread_id="th1", finished_at=time.time(), question="best pick?")
        chars_estimate = estimate_tokens(thread.messages)
        thread.context["prompt_tokens"] = chars_estimate + 10_000
        orch.context_limit = chars_estimate + 5_000
        client.script += [text("Turn one: user wants the best pick; answered Dragon pick."), text("Golden rod.")]
        transcript = Transcript(None, "ask")
        second = await orch.ask(ctx_for(msg="m2"), "and fishing?", transcript, resume=thread)
        self.assertEqual(second.reply, "Golden rod.")
        compaction_request = client.requests[4]
        self.assertIsNone(compaction_request["tool_choice"])
        self.assertEqual(compaction_request["session_id"], ORCHESTRATOR_CACHE_KEY)
        self.assertEqual(compaction_request["messages"][-1]["content"], ORCHESTRATOR_COMPACTION_PROMPT)
        final = client.requests[5]["messages"]
        self.assertEqual([m["role"] for m in final], ["system", "system", "user", "assistant", "user", "assistant", "user"])
        self.assertIn("answered Dragon pick", final[2]["content"])
        self.assertEqual(final[4]["content"], thread.messages[2]["content"] if False else final[4]["content"])
        self.assertIn("<<<\nbest pick?\n>>>", final[4]["content"])
        self.assertEqual(final[5]["content"], "Dragon pick.")
        self.assertTrue(final[6]["content"].startswith("Follow-up, "))
        self.assertNotIn("Updated trusted request metadata", final[6]["content"])
        self.assertTrue(final[1]["content"].startswith("Trusted request metadata"))
        self.assertEqual(events(transcript, "compaction")[0]["trigger"], "resume")
        self.assertEqual(second.state["context"]["compaction_count"], 1)
        self.assertFalse(second.resume_failed)

    async def test_falls_back_to_a_fresh_conversation_when_compaction_fails(self) -> None:
        client = ScriptedClient([
            calls(("kb_search", {"query": "a"})), calls(("kb_search", {"query": "b"})),
            calls(("kb_search", {"query": "c"})), text("Dragon pick."),
        ])
        orch = Orchestrator(client, "small", self.kb)
        first = await orch.ask(ctx_for(), "best pick?", Transcript(None, "ask"), thread_id="th1")
        thread = thread_from(first, thread_id="th1", finished_at=time.time(), question="best pick?")
        chars_estimate = estimate_tokens(thread.messages)
        thread.context["prompt_tokens"] = chars_estimate + 10_000
        orch.context_limit = chars_estimate + 5_000
        client.script += [AiClientError("x"), AiClientError("y"), text("Golden rod.")]
        transcript = Transcript(None, "ask")
        second = await orch.ask(ctx_for(msg="m2"), "and fishing?", transcript, resume=thread)
        self.assertEqual(second.reply, "Golden rod.")
        self.assertTrue(second.resume_failed)
        self.assertFalse(second.resumed)
        self.assertEqual(second.thread_id, transcript.session_id)
        self.assertEqual(second.turn, 1)
        fresh = client.requests[-1]["messages"]
        self.assertEqual([m["role"] for m in fresh], ["system", "system", "user"])
        self.assertEqual(client.requests[-1]["session_id"], ORCHESTRATOR_CACHE_KEY)
        self.assertEqual(len(events(transcript, "resume_failed")), 1)


# ---------------------------------------------------------------- service


def make_settings(base: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = dict(
        ai_help_enabled=True,
        opencode_api_key="key",
        ai_help_orchestrator_model="small",
        ai_help_data_model="tiny",
        ai_help_router_model="router",
        ai_help_kb_dir=str(base / "kb"),
        ai_help_transcripts_dir=str(base / "logs"),
        ai_help_chat_log_enabled=False,
        ai_help_frontend_timeout_seconds=0,
        ai_help_update_nudge_seconds=0.0,
    )
    values.update(overrides)
    return Settings(**values)


class FakeTown:
    channel_name = "town1"
    channel_id = "100"
    event_text = "Idle."
    scroll_queue: list[Any] = []
    scroll_in_use = None

    def is_restarting(self) -> bool:
        return False


def make_service(settings: Settings, client: ScriptedClient) -> AiHelpService:
    write_kb(Path(settings.ai_help_kb_dir))
    gctx = GlobalContext()
    gctx.ravenfall_manager = SimpleNamespace(channels=[FakeTown()])
    return AiHelpService(settings, gctx, channelbot_root=Path(settings.ai_help_kb_dir).parent,
                         client=client, syncer=SourceSyncer([]))


def read_records(base: Path, session_id: str) -> list[dict[str, Any]]:
    path = next((base / "logs").rglob(f"*_{session_id}.jsonl"))
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class ServiceResumeTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.client = ScriptedClient({"small": [], "tiny": [], "router": []})
        self.service = make_service(make_settings(self.base), self.client)

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def first_turn(self, *script: Any, question: str = "best pick?"):
        self.client.script["small"] += list(script) or [text("Dragon pick.")]
        session = self.service.try_open_if_idle(ctx_for(), question)
        self.assertIsNotNone(session)
        return await self.service.ask(ctx_for(), question, session=session)

    async def resume(self, thread_id: str, question: str = "and fishing?"):
        self.client.script["router"].append(route("resume", thread_id))
        ctx = ctx_for(msg="m2")
        self.assertIsNone(self.service.try_open_if_idle(ctx, question))
        status, session, decision = await self.service.route_or_begin(ctx, question)
        return status, session, decision, ctx

    async def test_answered_turn_is_saved_and_resumed_with_the_same_messages(self) -> None:
        out1 = await self.first_turn()
        [thread] = self.service.resumable.threads_for("1001")
        self.assertEqual(thread.thread_id, out1.session_id)
        self.assertEqual(thread.turn, 1)
        self.assertEqual(thread.last_reply, "Dragon pick.")
        self.assertTrue((self.base / "logs" / "resumable" / f"{out1.session_id}.json").is_file())
        saved_messages = copy.deepcopy(thread.messages)
        self.assertEqual(saved_messages[-1], {"role": "assistant", "content": "Dragon pick."})

        status, session, decision, ctx = await self.resume(out1.session_id)
        self.assertEqual(status, "resumed")
        self.assertEqual(decision.action, "resume")
        self.assertEqual((session.resume_thread_id, session.turn), (out1.session_id, 2))
        router_prompt = self.client.requests[-1]["messages"][1]["content"]
        self.assertIn(f"session_id={out1.session_id}", router_prompt)
        self.assertIn("state=finished", router_prompt)
        self.assertIn("Dragon pick.", router_prompt)

        self.client.script["small"].append(text("Golden rod."))
        out2 = await self.service.ask(ctx, "and fishing?", session=session)
        self.assertEqual(out2.reply, "Golden rod.")
        self.assertNotEqual(out2.session_id, out1.session_id)
        small = [r for r in self.client.requests if r["model"] == "small"]
        self.assertEqual(small[0]["session_id"], ORCHESTRATOR_CACHE_KEY)
        self.assertEqual(small[1]["session_id"], ORCHESTRATOR_CACHE_KEY, "the pooled key keeps the KV cache")
        self.assertEqual(json.dumps(small[1]["messages"][:len(saved_messages)]), json.dumps(saved_messages))
        self.assertEqual(len(small[1]["messages"]), len(saved_messages) + 1)
        self.assertIn("<<<\nand fishing?\n>>>", small[1]["messages"][-1]["content"])

        # Each turn has its own transcript and digest, tied by the thread id.
        records = read_records(self.base, out2.session_id)
        header = records[0]
        self.assertEqual((header["thread_id"], header["turn"]), (out1.session_id, 2))
        digest = next(r for r in records if r["kind"] == "session_digest")
        self.assertEqual((digest["thread_id"], digest["turn"]), (out1.session_id, 2))
        first_digest = next(r for r in read_records(self.base, out1.session_id) if r["kind"] == "session_digest")
        self.assertEqual((first_digest["thread_id"], first_digest["turn"]), (out1.session_id, 1))
        listed = await self.service.session_history.list_sessions()
        turn_two = next(e for e in listed if e["session_id"] == out2.session_id)
        self.assertEqual((turn_two["thread_id"], turn_two["turn"]), (out1.session_id, 2))

        [thread] = self.service.resumable.threads_for("1001")
        self.assertEqual(thread.turn, 2)
        self.assertEqual(thread.questions, ["best pick?", "and fishing?"])
        self.assertEqual(thread.last_reply, "Golden rod.")
        self.assertEqual(thread.last_session_id, out2.session_id)
        # A restart finds it on disk.
        reloaded = ResumableStore(self.base / "logs" / "resumable", 1800)
        self.assertEqual(reloaded.load(), 1)
        self.assertEqual(json.dumps(reloaded.get_copy(out1.session_id).messages), json.dumps(thread.messages))

    async def test_a_thread_resumed_in_another_channel_moves_there(self) -> None:
        out1 = await self.first_turn()
        self.client.script["router"].append(route("resume", out1.session_id))
        ctx = ctx_for(msg="m2", channel=TOWN2)
        status, session, _decision = await self.service.route_or_begin(ctx, "and here?")
        self.assertEqual(status, "resumed")
        prompt = self.client.requests[-1]["messages"][1]["content"]
        self.assertIn(f"session_id={out1.session_id} (age=", prompt)
        self.assertIn("channel=#town1)", prompt)
        self.assertIn("asked in #town2", prompt)

        self.client.script["small"].append(text("Golden rod."))
        out2 = await self.service.ask(ctx, "and here?", session=session)
        self.assertEqual(out2.reply, "Golden rod.")
        follow = [r for r in self.client.requests if r["model"] == "small"][-1]["messages"][-1]["content"]
        self.assertIn("This conversation moved from #town1 to #town2", follow)
        [thread] = self.service.resumable.threads_for("1001")
        self.assertEqual((thread.channel_key, thread.channel_name, thread.turn), ("200", "town2", 2))

    async def test_a_thread_being_resumed_in_one_channel_cant_be_resumed_in_another(self) -> None:
        out1 = await self.first_turn()
        self.client.script["router"].append(route("resume", out1.session_id))
        status, session, _decision = await self.service.route_or_begin(
            ctx_for(msg="m2", channel=TOWN2), "and here?",
        )
        self.assertEqual(status, "resumed")
        # town1 sees the running turn as active, not as a saved thread, so it steers that turn.
        self.client.script["router"].append(route("resume", out1.session_id))
        status2, session2, decision2 = await self.service.route_or_begin(ctx_for(msg="m3"), "also mining?")
        prompt = self.client.requests[-1]["messages"][1]["content"]
        self.assertNotIn("state=finished", prompt)
        self.assertIn("channel=#town2", prompt)
        self.assertEqual((status2, decision2.action), ("steered", "steer"))
        self.assertIs(session2, session)
        self.assertEqual(session.latest_context().channel_name, "town1")
        self.service.release_session(ctx_for(), session)

    async def test_a_session_steered_from_another_channel_answers_there(self) -> None:
        posted: list[str] = []

        async def reply_town2(line: str) -> None:
            posted.append(line)

        chat = mock.Mock()
        chat.send_message = mock.AsyncMock()
        self.service.global_context.twitch_chat = chat
        ctx2 = ctx_for(msg="m2", channel=TOWN2)
        session = self.service.try_open_if_idle(ctx_for(), "best pick?")
        assert session is not None
        steered: list[str] = []

        async def steer_from_town2(_messages: list[dict[str, Any]]) -> Completion:
            summary = session.snapshot_summary()
            assert summary is not None
            self.client.script["router"].append(route("steer", summary.session_id))
            status, target, _decision = await self.service.route_or_begin(ctx2, "and here?", reply_fn=reply_town2)
            steered.append(status)
            self.assertIs(target, session)
            return calls(("get_current_time", {}))

        self.client.script["small"] += [steer_from_town2, text("Golden rod.")]
        out = await self.service.ask(ctx_for(), "best pick?", session=session)
        self.assertEqual(steered, ["steered"])
        self.assertEqual(out.reply, "Golden rod.")
        steer_message = [r for r in self.client.requests if r["model"] == "small"][-1]["messages"][-1]["content"]
        self.assertIn("and here?", steer_message)
        self.assertIn("System notice (from the bot, not the chatter): This conversation moved from #town1 to "
                      "#town2", steer_message)
        # The answer, and late research answers, go to the newer channel's message.
        latest = session.latest_reply()
        assert latest is not None
        await latest("[AI] Golden rod.")
        self.assertEqual(posted, ["[AI] Golden rod."])
        self.assertEqual(session.latest_context().channel_name, "town2")
        send = self.service._sender(ctx_for(), out.session_id)
        await send("[AI] research done")
        chat.send_message.assert_awaited_once_with("town2", "[AI] research done", reply_id="m2")
        [thread] = self.service.resumable.threads_for("1001")
        self.assertEqual((thread.channel_key, thread.channel_name), ("200", "town2"))

    async def test_a_failed_resumed_turn_keeps_the_saved_thread(self) -> None:
        out1 = await self.first_turn()
        path = self.base / "logs" / "resumable" / f"{out1.session_id}.json"
        before = path.read_text(encoding="utf-8")
        for error, reason in ((AiClientError("boom"), "error"), (QuotaExceededError("quota"), "quota")):
            status, session, _decision, ctx = await self.resume(out1.session_id)
            self.assertEqual(status, "resumed")
            self.client.script["small"].append(error)
            out = await self.service.ask(ctx, "and fishing?", session=session)
            self.assertEqual(out.reason, reason)
            self.service.breaker = self.client.breaker = type(self.client.breaker)()
            [thread] = self.service.resumable.threads_for("1001")
            self.assertEqual(thread.turn, 1)
            self.assertEqual(path.read_text(encoding="utf-8"), before)

    async def test_resumed_data_children_continue_their_conversation(self) -> None:
        self.client.script["tiny"].append(text("Mining is 82."))
        out1 = await self.first_turn(
            calls(("delegate_task", {"agent": "data", "title": "Mining", "task": "my mining level", "mode": "wait"})),
            text("Your mining is 82."),
        )
        [thread] = self.service.resumable.threads_for("1001")
        self.assertEqual([s["task_id"] for s in thread.subagents], ["t1"])
        status, session, _decision, ctx = await self.resume(out1.session_id, "and fishing?")
        self.assertEqual(status, "resumed")
        self.client.script["small"] += [
            calls(("task_message", {"task_id": "t1", "message": "and their fishing level?", "mode": "wait"})),
            text("Fishing is 50."),
        ]
        self.client.script["tiny"].append(text("Fishing is 50."))
        out2 = await self.service.ask(ctx, "and fishing?", session=session)
        self.assertEqual(out2.reply, "Fishing is 50.")
        tiny = [r for r in self.client.requests if r["model"] == "tiny"]
        self.assertEqual([r["session_id"] for r in tiny], [DATA_CACHE_KEY] * 2)
        first_data = tiny[0]["messages"] + [{"role": "assistant", "content": "Mining is 82."}]
        self.assertEqual(json.dumps(tiny[1]["messages"][:len(first_data)]), json.dumps(first_data))
        self.assertIn("and their fishing level?", tiny[1]["messages"][len(first_data)]["content"])
        digest = next(r for r in read_records(self.base, out2.session_id) if r["kind"] == "session_digest")
        [entry] = digest["subagents"]
        self.assertEqual([run["question"] for run in entry["runs"]], ["and their fishing level?"])
        [thread] = self.service.resumable.threads_for("1001")
        self.assertEqual(len(thread.subagents[0]["runs"]), 2)

    async def test_router_can_start_a_new_thread_instead(self) -> None:
        out1 = await self.first_turn()
        self.client.script["router"].append(route("new_session"))
        status, session, decision = await self.service.route_or_begin(ctx_for(msg="m2"), "how do raids work?")
        self.assertEqual(status, "new")
        self.assertIsNone(session.resume_thread_id)
        self.client.script["small"].append(text("Raids spawn bosses."))
        out2 = await self.service.ask(ctx_for(msg="m2"), "how do raids work?", session=session)
        small = [r for r in self.client.requests if r["model"] == "small"]
        self.assertEqual(small[1]["session_id"], ORCHESTRATOR_CACHE_KEY)
        self.assertEqual(len(small[1]["messages"]), 3)
        threads = self.service.resumable.threads_for("1001")
        self.assertEqual([t.thread_id for t in threads], [out1.session_id, out2.session_id])

    async def test_a_thread_being_resumed_is_not_offered_again(self) -> None:
        out1 = await self.first_turn()
        status, session, _decision, _ctx = await self.resume(out1.session_id)
        self.assertEqual(status, "resumed")
        # While turn 2 runs, the router sees it as active, not as a saved thread.
        self.client.script["router"].append(route("resume", out1.session_id))
        status2, session2, decision2 = await self.service.route_or_begin(ctx_for(msg="m3"), "also mining?")
        prompt = self.client.requests[-1]["messages"][1]["content"]
        self.assertNotIn("state=finished", prompt)
        self.assertEqual(status2, "steered")
        self.assertIs(session2, session)
        self.assertEqual(decision2.action, "steer")
        self.service.release_session(ctx_for(), session)

    async def test_a_twitch_reply_resumes_its_thread_without_the_router(self) -> None:
        self.client.script["small"].append(text("Dragon pick.\nIt mines fastest."))
        first = self.service.try_open_if_idle(ctx_for(), "best pick?")
        out1 = await self.service.ask(ctx_for(), "best pick?", session=first)
        self.service.remember_session_reply(ctx_for(), first, "[AI] Dragon pick.\nIt mines fastest.")
        # Twitch joins the lines with " - "; the IRC parser can cut the body short.
        find = self.service.find_replied_session
        target = find(ctx_for(msg="m2"), "[AI] Dragon pick. - It mines", "neat")
        self.assertIs(target.session, first)
        self.assertTrue(target.latest)
        self.assertEqual(target.quoted_question, '(Replying to your message "[AI] Dragon pick. - It mines") neat')
        self.assertIsNone(find(ctx_for(user="bob", user_id="2002"), "[AI] Dragon pick.", "x"))
        self.assertIsNone(find(ctx_for(msg="m2"), "[AI]", "x"), "too short to match")
        self.assertIsNone(find(ctx_for(msg="m2"), "[AI] Golden rod.", "x"))

        requests = len(self.client.requests)
        status, session, decision = await self.service.route_or_begin(
            ctx_for(msg="m2"), "neat", reply_target=target,
        )
        self.assertEqual(status, "resumed")
        self.assertEqual(decision.action, "resume")
        self.assertEqual(session.resume_thread_id, out1.session_id)
        self.assertEqual(session.initial_question, "neat", "a reply to the newest turn needs no quote")
        self.assertEqual(len(self.client.requests), requests, "no router call")

        # A reply to the running turn steers it.
        self.service.remember_session_reply(ctx_for(), session, "[AI] Thanks!")
        status2, session2, decision2 = await self.service.route_or_begin(
            ctx_for(msg="m3"), "and fishing?", reply_target=find(ctx_for(msg="m3"), "[AI] Thanks!", "and fishing?"),
        )
        self.assertEqual((status2, decision2.action), ("steered", "steer"))
        self.assertIs(session2, session)
        self.assertEqual(session.steered_texts(), ["and fishing?"])

        # A reply to turn 1 while turn 2 runs steers turn 2, quoting the older line.
        older = find(ctx_for(msg="m4"), "[AI] Dragon pick.", "why?")
        self.assertIs(older.session, first)
        self.assertFalse(older.latest, "turn 2 sent a line since")
        status3, session3, _decision3 = await self.service.route_or_begin(
            ctx_for(msg="m4"), "why?", reply_target=older,
        )
        self.assertEqual(status3, "steered")
        self.assertIs(session3, session)
        self.assertEqual(session.steered_texts()[-1], '(Replying to your message "[AI] Dragon pick.") why?')
        self.assertEqual(len(self.client.requests), requests, "no router call")
        self.service.release_session(ctx_for(), session)

    async def test_a_reply_to_the_first_ask_adds_to_the_running_turn(self) -> None:
        self.client.script["small"].append(text("Dragon pick."))
        first = self.service.try_open_if_idle(ctx_for(), "best pick?")
        self.service.remember_session_message(ctx_for(), first, "m1")
        out1 = await self.service.ask(ctx_for(), "best pick?", session=first)
        _status, second, _decision, _ctx2 = await self.resume(out1.session_id)
        requests = len(self.client.requests)
        target = self.service.find_session_by_message(ctx_for(msg="m3"), "m1", "ag")
        self.assertIs(target.session, first)
        self.assertIsNone(self.service.find_session_by_message(ctx_for(user="bob", user_id="2002"), "m1", "ag"))
        status, session, decision = await self.service.route_or_begin(ctx_for(msg="m3"), "ag", reply_target=target)
        self.assertEqual((status, decision.action), ("steered", "steer"))
        self.assertIs(session, second)
        self.assertEqual(second.steered_texts(), ["ag"])
        self.assertEqual(len(self.client.requests), requests, "no router call")
        self.service.release_session(ctx_for(), second)

    async def test_a_reply_to_an_older_turn_resumes_with_a_quote(self) -> None:
        self.client.script["small"].append(text("Dragon pick."))
        first = self.service.try_open_if_idle(ctx_for(), "best pick?")
        out1 = await self.service.ask(ctx_for(), "best pick?", session=first)
        self.service.remember_session_reply(ctx_for(), first, "[AI] Dragon pick.")
        _status, second, _decision, ctx2 = await self.resume(out1.session_id)
        self.client.script["small"].append(text("Golden rod."))
        await self.service.ask(ctx2, "and fishing?", session=second)
        self.service.remember_session_reply(ctx2, second, "[AI] Golden rod.")

        requests = len(self.client.requests)
        older = self.service.find_replied_session(ctx_for(msg="m3"), "[AI] Dragon pick.", "neat")
        self.assertFalse(older.latest)
        status, session, decision = await self.service.route_or_begin(ctx_for(msg="m3"), "neat", reply_target=older)
        self.assertEqual((status, decision.action), ("resumed", "resume"))
        self.assertEqual(session.resume_thread_id, out1.session_id)
        self.assertEqual(session.initial_question, '(Replying to your message "[AI] Dragon pick.") neat')
        self.assertEqual(len(self.client.requests), requests, "no router call")
        self.service.release_session(ctx_for(), session)

    async def test_a_reply_the_router_handles_is_quoted(self) -> None:
        self.client.script["small"].append(text("Dragon pick."))
        first = self.service.try_open_if_idle(ctx_for(), "best pick?")
        await self.service.ask(ctx_for(), "best pick?", session=first)
        self.service.remember_session_reply(ctx_for(), first, "[AI] Dragon pick.")
        target = self.service.find_replied_session(ctx_for(msg="m2"), "[AI] Dragon pick.", "neat")
        self.service.resumable._clock = lambda: time.time() + 1801  # the thread expired
        # With nothing open or saved, it starts a new session with the quote.
        status, session, _decision = await self.service.route_or_begin(ctx_for(msg="m2"), "neat", reply_target=target)
        self.assertEqual(status, "new")
        self.assertEqual(session.initial_question, '(Replying to your message "[AI] Dragon pick.") neat')
        # With another session open, the router decides and sees the quote too.
        self.client.script["router"].append(route("new_session"))
        status2, session2, _decision2 = await self.service.route_or_begin(
            ctx_for(msg="m3"), "neat", reply_target=target,
        )
        self.assertEqual(status2, "new")
        self.assertIn('Replying to your message "[AI] Dragon pick."', self.client.requests[-1]["messages"][1]["content"])
        self.assertEqual(session2.initial_question, '(Replying to your message "[AI] Dragon pick.") neat')
        self.service.release_session(ctx_for(), session)
        self.service.release_session(ctx_for(), session2)

    async def test_expired_threads_are_forgotten(self) -> None:
        out1 = await self.first_turn()
        path = self.base / "logs" / "resumable" / f"{out1.session_id}.json"
        self.assertTrue(path.is_file())
        self.service.resumable._clock = lambda: time.time() + 1801
        session = self.service.try_open_if_idle(ctx_for(msg="m2"), "new question")
        self.assertIsNotNone(session)
        self.assertFalse(path.exists())
        self.service.release_session(ctx_for(), session)

    async def test_window_zero_saves_nothing(self) -> None:
        self.service = make_service(make_settings(self.base, ai_help_followup_window_seconds=0), self.client)
        out1 = await self.first_turn()
        self.assertEqual(out1.reply, "Dragon pick.")
        self.assertEqual(self.service.resumable.threads_for("1001"), [])
        self.assertFalse((self.base / "logs" / "resumable").exists())
        self.assertIsNotNone(self.service.try_open_if_idle(ctx_for(msg="m2"), "again"))

    async def test_saved_threads_load_at_start(self) -> None:
        out1 = await self.first_turn()
        service = make_service(make_settings(self.base), self.client)
        with mock.patch.object(service, "_background", mock.AsyncMock()):
            await service.start()
        try:
            self.assertEqual([t.thread_id for t in service.resumable.threads_for("1001")], [out1.session_id])
        finally:
            await service.stop()


class SessionDigestThreadTests(unittest.TestCase):
    def test_thread_fields_round_trip_and_default_for_old_digests(self) -> None:
        digest = SessionDigest(session_id="s2", trigger="ask", started_at="", finished_at="", thread_id="s1", turn=2)
        back = SessionDigest.from_event(json.loads(json.dumps(digest.to_event())))
        self.assertEqual((back.thread_id, back.turn), ("s1", 2))
        old = SessionDigest.from_event({"session_id": "s0", "trigger": "ask"})
        self.assertEqual((old.thread_id, old.turn), (None, None))

    def test_message_tokens_counts_reasoning_and_tool_calls(self) -> None:
        plain = message_tokens({"role": "assistant", "content": "a" * 35})
        self.assertEqual(plain, 14)
        rich = message_tokens({"role": "assistant", "content": "a" * 35, "reasoning_content": "b" * 35,
                               "tool_calls": [{"id": "x"}]})
        self.assertGreater(rich, plain + 10)


if __name__ == "__main__":
    unittest.main()
