"""Unit and integration tests for the deferred Markdown `document` tool.

Run with: uv run python -m unittest tests.test_ai_help_document
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bot.ai_help.client import AiClientError, ToolError
from bot.ai_help.chat_transcript import ToolCall, describe_run
from bot.ai_help.data_agent import DataAgent
from bot.ai_help.doc_store import DocumentStore
from bot.ai_help.document import (
    AUTO_PASTE_MAX_CHARS,
    BORKEDBIN_MARKDOWN_GUIDE,
    DOCUMENT_REPLY_MAX_CHARS,
    DOCUMENT_URL_PLACEHOLDER,
    MAX_COMBINED_BYTES,
    MAX_DOCUMENT_BYTES,
    MAX_READ_CHARS,
    MAX_TITLE_CHARS,
    MAX_WIDGET_HTML_BYTES,
    MAX_WIDGETS,
    DocumentPublication,
    DraftDocument,
    finalize_document_reply,
    lint_borkedbin_markdown,
    lint_site_markdown,
    lint_widget_html,
    make_document_tool,
    make_document_tools,
    fit_reply_with_url,
    markdown_guide,
    resolve_document_url,
    strip_document_placeholder,
)
from bot.ai_help.doc_markdown import document_sections, section_anchors
from bot.ai_help.kb import KBStore, dump_note
from bot.ai_help.orchestrator import Orchestrator
from bot.ai_help.researcher import CodeResearcher, ResearchJob
from bot.ai_help.sandbox import SourceSandbox
from bot.ai_help.service import AiHelpService
from bot.ai_help.session_store import SessionDigest
from bot.ai_help.subagents import SubagentRecord, format_completion_notice
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import AskContext, AskSession, Requester
from bot.commands.global_context import GlobalContext
from tests.ai_help_fakes import ScriptedClient, calls, text
from tests.async_case import AsyncTestCase


def _write_note(root: Path, rel: str, title: str, summary: str, body: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    __ = target.write_text(dump_note({"title": title, "summary": summary, "sources": ["ravennest:D.cs"]}, body), encoding="utf-8")

CTX = AskContext(
    caller_username="alice",
    caller_user_id="1001",
    caller_role="user",
    channel_name="town1",
    channel_id="100",
    is_managed_town=True,
    message_id="msg-1",
)


class DraftDocumentTests(unittest.TestCase):
    def test_write_edit_read_and_clear(self) -> None:
        doc = DraftDocument()
        self.assertTrue(doc.is_empty())
        self.assertEqual(doc.read()["exists"], False)

        res = doc.write("# Mining Gear\n\n| Item | Bonus |\n| --- | --- |\n| Pick | +5% |", title="  Mining   Gear  ", agent="data")
        self.assertEqual(res["title"], "Mining Gear")
        self.assertEqual(res["version"], 1)
        self.assertFalse(doc.is_empty())
        self.assertEqual(doc.last_edited_by, "data")

        added = doc.edit(
            old_text="| Pick | +5% |",
            new_text="| Pick | +5% |\n\n## Notes\n\n- Works on all islands.",
            agent="orchestrator",
        )
        self.assertEqual(added["version"], 2)
        self.assertIn("| Pick | +5% |\n\n## Notes", doc.content)

        edited = doc.edit(old_text="| Pick | +5% |", new_text="| Dragon Pick | +15% |", title="Best Mining Gear", agent="orchestrator")
        self.assertEqual(edited["replacements"], 1)
        self.assertEqual(edited["title"], "Best Mining Gear")
        self.assertEqual(edited["version"], 3)
        self.assertIn("| Dragon Pick | +15% |", doc.content)

        full = doc.read()
        self.assertTrue(full["exists"])
        self.assertEqual(full["title"], "Best Mining Gear")
        self.assertEqual(full["version"], 3)
        self.assertIn("## Notes", full["content"])

        sliced = doc.read(start_line=1, end_line=2)
        self.assertEqual(sliced["showing_lines"], "1-2")
        self.assertEqual(sliced["content"], "1: # Mining Gear\n2: ")

        cleared = doc.clear(agent="orchestrator")
        self.assertTrue(cleared["had_content"])
        self.assertEqual(cleared["version"], 4)
        self.assertTrue(doc.is_empty())
        self.assertEqual(doc.title, "")

    def test_read_numbers_lines_and_edit_rejects_copied_numbers(self) -> None:
        doc = DraftDocument()
        __ = doc.write("# Gear\n\n- Pick\n- Axe")
        self.assertEqual(doc.read()["content"], "1: # Gear\n2: \n3: - Pick\n4: - Axe")
        self.assertEqual(doc.read(start_line=3)["content"], "3: - Pick\n4: - Axe")
        with self.assertRaisesRegex(ToolError, "leave out the line numbers"):
            __ = doc.edit(old_text="3: - Pick", new_text="- Dragon Pick")
        self.assertEqual(doc.content, "# Gear\n\n- Pick\n- Axe")

    def test_edit_errors_and_replace_all_and_title_only(self) -> None:
        doc = DraftDocument()
        with self.assertRaises(ToolError):
            __ = doc.edit(old_text="x", new_text="y")

        __ = doc.write("foo bar foo", title="Original")
        with self.assertRaises(ToolError):
            __ = doc.edit(old_text="missing", new_text="z")
        with self.assertRaises(ToolError):
            __ = doc.edit(old_text="foo", new_text="baz")

        res = doc.edit(old_text="foo", new_text="baz", replace_all=True)
        self.assertEqual(res["replacements"], 2)
        self.assertEqual(doc.content, "baz bar baz")

        renamed = doc.edit(title="Renamed Title")
        self.assertEqual(renamed["replacements"], 0)
        self.assertEqual(doc.title, "Renamed Title")
        self.assertEqual(doc.content, "baz bar baz")

        with self.assertRaises(ToolError):
            __ = doc.edit(old_text="baz bar baz", new_text="   ")

    def test_size_and_title_limits_and_read_truncation(self) -> None:
        doc = DraftDocument()
        long_title = "T" * 120
        __ = doc.write("valid", title=long_title)
        self.assertEqual(len(doc.title), MAX_TITLE_CHARS)

        too_big = "x" * (MAX_DOCUMENT_BYTES + 1)
        with self.assertRaises(ToolError):
            __ = doc.write(too_big)
        self.assertEqual(doc.content, "valid")

        with self.assertRaises(ToolError):
            __ = doc.edit(old_text="valid", new_text=too_big)
        self.assertEqual(doc.content, "valid")

        big_but_valid = "\n".join(f"line {i}: " + ("a" * 80) for i in range(200))
        __ = doc.write(big_but_valid)
        read_res = doc.read()
        self.assertTrue(read_res.get("truncated"))
        self.assertLessEqual(len(read_res["content"]), MAX_READ_CHARS + 80)

    def test_snapshot_and_restore_if_token(self) -> None:
        doc = DraftDocument()
        __ = doc.write("initial", title="T0", agent="orchestrator", edit_token="tok-0")
        snap = doc.snapshot()

        __ = doc.edit(old_text="initial", new_text="initial\n\npartial from data", agent="data", edit_token="tok-data")
        self.assertIn("partial from data", doc.content)

        # Wrong token does not roll back.
        self.assertFalse(doc.restore_if_token(snap, "other-token"))
        self.assertIn("partial from data", doc.content)

        # Matching token rolls back cleanly.
        self.assertTrue(doc.restore_if_token(snap, "tok-data"))
        self.assertEqual(doc.content, "initial")
        self.assertEqual(doc.version, snap.version)


class BorkedBinMarkdownLintTests(unittest.TestCase):
    def test_clean_borkedbin_markdown_has_no_warnings(self) -> None:
        md = (
            "# Raid Gear\n\n"
            "Use `!craft <item>` or visit [Wiki](https://example.com) or <https://example.com>.\n\n"
            "| Item | Bonus |\n"
            "| --- | --- |\n"
            "| Dragon Helm | **+15%** |\n\n"
            "- Top tier\n"
            "    - Nested with 4 spaces\n"
            "- Inline code `<br>` and `~~ok~~` are ignored\n\n"
            "```html\n<details><summary>ignored in fence</summary></details>\n~~also ignored~~\n```\n"
        )
        self.assertEqual(lint_borkedbin_markdown(md), [])

    def test_detects_html_gfm_and_missing_blank_lines(self) -> None:
        md = (
            "Intro line\n"
            "| A | B |\n"
            "| --- | --- |\n"
            "| 1 | 2 |\n\n"
            "Another intro\n"
            "- item 1\n"
            "- [x] task item\n\n"
            "Use <br> and ~~strike~~ here.\n"
        )
        warnings = lint_borkedbin_markdown(md)
        joined = " ".join(warnings)
        self.assertIn("Raw HTML", joined)
        self.assertIn("strikethrough", joined)
        self.assertIn("pipe tables", joined)
        self.assertIn("before lists", joined)

    def test_strip_document_placeholder_cleans_punctuation(self) -> None:
        self.assertEqual(strip_document_placeholder("Full list: {{document_url}}"), "Full list")
        self.assertEqual(strip_document_placeholder("See {{ DOCUMENT_URL }} for details."), "See for details.")
        self.assertEqual(strip_document_placeholder("Plain reply"), "Plain reply")
        self.assertEqual(strip_document_placeholder("Full breakdown here {document_url}"), "Full breakdown here")


class FinalizeDocumentReplyTests(AsyncTestCase):
    async def test_substitutes_placeholder_and_uploads_once(self) -> None:
        doc = DraftDocument()
        __ = doc.write("# Table\n\n| A | B |\n| --- | --- |\n| 1 | 2 |", title="My Table", agent="orchestrator")
        paste = mock.AsyncMock(return_value="https://bin.example/doc1")
        transcript = Transcript(None, "ask")
        client = ScriptedClient([])

        reply, url = await finalize_document_reply(
            doc=doc,
            reply=f"Here is the full table: {DOCUMENT_URL_PLACEHOLDER}",
            paste=paste,
            fallback_title="!ask: table",
            budget=480,
            client=client,
            model="small",
            messages=[],
            transcript=transcript,
            agent="orchestrator",
        )
        self.assertEqual(url, "https://bin.example/doc1")
        self.assertEqual(reply, "Here is the full table: https://bin.example/doc1")
        paste.assert_awaited_once_with("My Table", doc.content, True)
        side_effects = [e for e in transcript.events if e["kind"] == "side_effect"]
        self.assertEqual(len(side_effects), 1)
        self.assertEqual(side_effects[0]["what"], "paste")
        self.assertEqual(side_effects[0]["url"], "https://bin.example/doc1")

    async def test_substitutes_single_brace_placeholder(self) -> None:
        doc = DraftDocument()
        __ = doc.write("Details", title="Details", agent="researcher")
        paste = mock.AsyncMock(return_value="https://bin.example/doc2")
        reply, url = await finalize_document_reply(
            doc=doc, reply="Keep the mace: full breakdown here {document_url}", paste=paste,
            fallback_title="x", budget=480, client=ScriptedClient([]), model="small", messages=[],
        )
        self.assertEqual(url, "https://bin.example/doc2")
        self.assertEqual(reply, "Keep the mace: full breakdown here https://bin.example/doc2")

    async def test_appends_url_when_placeholder_omitted(self) -> None:
        doc = DraftDocument()
        __ = doc.write("Details", title="Details")
        paste = mock.AsyncMock(return_value="https://bin.example/doc2")
        reply, url = await finalize_document_reply(
            doc=doc,
            reply="I put the full breakdown in the document.",
            paste=paste,
            fallback_title="!ask: details",
            budget=480,
            client=ScriptedClient([]),
            model="small",
            messages=[],
        )
        self.assertEqual(url, "https://bin.example/doc2")
        self.assertEqual(reply, "I put the full breakdown in the document. https://bin.example/doc2")

    async def test_empty_doc_strips_stray_placeholder_without_uploading(self) -> None:
        doc = DraftDocument()
        paste = mock.AsyncMock(return_value="https://bin.example/never")
        reply, url = await finalize_document_reply(
            doc=doc,
            reply=f"Quick answer: {DOCUMENT_URL_PLACEHOLDER}",
            paste=paste,
            fallback_title="!ask: quick",
            budget=480,
            client=ScriptedClient([]),
            model="small",
            messages=[],
        )
        self.assertIsNone(url)
        self.assertEqual(reply, "Quick answer")
        paste.assert_not_awaited()

    async def test_upload_failure_is_graceful(self) -> None:
        doc = DraftDocument()
        __ = doc.write("Long content", title="Guide")
        paste = mock.AsyncMock(side_effect=RuntimeError("borkedbin down"))
        transcript = Transcript(None, "ask")
        reply, url = await finalize_document_reply(
            doc=doc,
            reply=f"Full guide: {DOCUMENT_URL_PLACEHOLDER}",
            paste=paste,
            fallback_title="!ask: guide",
            budget=480,
            client=ScriptedClient([]),
            model="small",
            messages=[],
            transcript=transcript,
            agent="orchestrator",
        )
        self.assertIsNone(url)
        self.assertNotIn("{{document_url}}", reply)
        self.assertIn("couldn't upload", reply)
        self.assertTrue(any(e["kind"] == "document_publish_failed" for e in transcript.events))

    async def test_overflow_with_existing_document_does_not_upload_twice(self) -> None:
        doc = DraftDocument()
        __ = doc.write("# Full Guide\n\nLots of detail.", title="Full Guide")
        paste = mock.AsyncMock(return_value="https://bin.example/only-once")
        client = ScriptedClient([text("Short summary here: https://bin.example/only-once")])
        huge_chat_reply = "This chat reply is way too long even though a doc exists. " * 25
        messages = [{"role": "assistant", "content": huge_chat_reply}]
        tools = [make_document_tool(doc, agent="orchestrator")]

        reply, url = await finalize_document_reply(
            doc=doc,
            reply=f"{huge_chat_reply} {DOCUMENT_URL_PLACEHOLDER}",
            paste=paste,
            fallback_title="!ask: guide",
            budget=480,
            client=client,
            model="small",
            messages=messages,
            tools=tools,
        )
        self.assertEqual(url, "https://bin.example/only-once")
        self.assertEqual(reply, "Short summary here: https://bin.example/only-once")
        paste.assert_awaited_once_with("Full Guide", "# Full Guide\n\nLots of detail.", True)
        self.assertEqual(len(client.requests), 1)
        self.assertIsNone(client.requests[0]["tool_choice"])
        self.assertEqual(client.requests[0]["tools"], ["document"])

    async def test_bloated_chat_reply_with_document_is_condensed_to_one_short_message(self) -> None:
        doc = DraftDocument()
        __ = doc.write("# Comparison\n\nSoulreaver vs dual-wield.", title="Comparison")
        paste = mock.AsyncMock(return_value="https://bin.example/cmp1")
        client = ScriptedClient([text("Soulreaver wins on power at speed cap. https://bin.example/cmp1")])
        # Fits in 1 full Twitch message (480), but exceeds DOCUMENT_REPLY_MAX_CHARS (300).
        dense_reply = ("Not really — matching both caps wastes dual-wield swing speed. " * 6).strip()
        self.assertGreater(len(dense_reply) + len(" https://bin.example/cmp1"), DOCUMENT_REPLY_MAX_CHARS)
        self.assertLess(len(dense_reply) + len(" https://bin.example/cmp1"), 480)

        reply, url = await finalize_document_reply(
            doc=doc,
            reply=f"{dense_reply} {DOCUMENT_URL_PLACEHOLDER}",
            paste=paste,
            fallback_title="!ask: compare",
            budget=480,
            client=client,
            model="small",
            messages=[{"role": "assistant", "content": dense_reply}],
        )
        self.assertEqual(url, "https://bin.example/cmp1")
        self.assertEqual(reply, "Soulreaver wins on power at speed cap. https://bin.example/cmp1")
        paste.assert_awaited_once()
        self.assertEqual(len(client.requests), 1)

    async def test_auto_overflow_pastes_above_auto_paste_max_chars_but_keeps_clean_two_part_replies(self) -> None:
        # A clean two-part reply under AUTO_PASTE_MAX_CHARS stays directly in chat without pasting.
        paste_short = mock.AsyncMock(return_value="https://bin.example/unused")
        two_part = ("First beat gives the verdict clearly.\n\n" + "Second beat explains the steps. " * 8).strip()
        self.assertLess(len(two_part), AUTO_PASTE_MAX_CHARS)
        reply_short, url_short = await finalize_document_reply(
            doc=DraftDocument(),
            reply=two_part,
            paste=paste_short,
            fallback_title="!ask: steps",
            budget=480,
            client=ScriptedClient([]),
            model="small",
            messages=[],
        )
        self.assertIsNone(url_short)
        self.assertEqual(reply_short, two_part)
        paste_short.assert_not_awaited()

        # An essay over AUTO_PASTE_MAX_CHARS (even if it fits in 2 full 480-char messages) auto-pastes.
        paste_long = mock.AsyncMock(return_value="https://bin.example/essay")
        essay = ("This sentence packs way too many details for a single Twitch chat reply. " * 9).strip()
        self.assertGreater(len(essay), AUTO_PASTE_MAX_CHARS)
        self.assertLess(len(essay), 900)
        client = ScriptedClient([text("Short headline here: https://bin.example/essay")])
        reply_long, url_long = await finalize_document_reply(
            doc=DraftDocument(),
            reply=essay,
            paste=paste_long,
            fallback_title="!ask: essay",
            budget=480,
            client=client,
            model="small",
            messages=[{"role": "assistant", "content": essay}],
        )
        self.assertEqual(url_long, "https://bin.example/essay")
        self.assertEqual(reply_long, "Short headline here: https://bin.example/essay")
        paste_long.assert_awaited_once()
        self.assertEqual(len(client.requests), 1)

    async def test_overflow_formats_into_document_tool_before_uploading(self) -> None:
        doc = DraftDocument()
        doc_tool = make_document_tool(doc, agent="orchestrator")
        other_called = False

        async def other_handler() -> dict[str, str]:
            nonlocal other_called
            other_called = True
            return {"ok": "nope"}

        from bot.ai_help.types import Tool
        other_tool = Tool("kb_read", "read", {"type": "object", "properties": {}}, other_handler)
        tools = [other_tool, doc_tool]
        paste = mock.AsyncMock(return_value="https://bin.example/formatted")
        transcript = Transcript(None, "ask")
        essay = ("Plain chat text without markdown that ran way past the chat limit. " * 11).strip()
        formatted = "# EXP Stacking\n\n- Boosts add into one stack\n- Tower +30% multiplies on top"
        client = ScriptedClient([
            calls(
                ("kb_read", {}),
                ("document", {"action": "write", "title": "How EXP Stacking Works", "content": formatted}),
            ),
            text(f"Boosts add, rested doubles the stack, tower multiplies on top. {DOCUMENT_URL_PLACEHOLDER}"),
        ])
        messages = [{"role": "assistant", "content": essay}]

        reply, url = await finalize_document_reply(
            doc=doc,
            reply=essay,
            paste=paste,
            fallback_title="!ask: exp stacking",
            budget=480,
            client=client,
            model="small",
            messages=messages,
            tools=tools,
            transcript=transcript,
            agent="orchestrator",
        )
        self.assertFalse(other_called, "non-document tools must not run during overflow formatting")
        self.assertEqual(url, "https://bin.example/formatted")
        self.assertEqual(
            reply,
            "Boosts add, rested doubles the stack, tower multiplies on top. https://bin.example/formatted",
        )
        paste.assert_awaited_once_with("How EXP Stacking Works", formatted, True)
        self.assertEqual(len(client.requests), 2)
        self.assertEqual(client.requests[0]["tools"], ["kb_read", "document"])
        self.assertIsNone(client.requests[1]["tool_choice"])
        side_effects = [e for e in transcript.events if e["kind"] == "side_effect"]
        self.assertEqual(len(side_effects), 1)
        self.assertTrue(side_effects[0].get("auto_overflow"))

    async def test_overflow_tightens_to_chat_reply_without_creating_document(self) -> None:
        doc = DraftDocument()
        tools = [make_document_tool(doc, agent="orchestrator")]
        paste = mock.AsyncMock(return_value="https://bin.example/unused")
        transcript = Transcript(None, "ask")
        essay = ("Plain chat text that ran slightly past the Twitch chat limit. " * 10).strip()
        short_reply = "Nothing — during Magic training only the staff counts; daggers are skipped."
        client = ScriptedClient([text(short_reply)])
        messages = [{"role": "assistant", "content": essay}]

        reply, url = await finalize_document_reply(
            doc=doc,
            reply=essay,
            paste=paste,
            fallback_title="!ask: daggers",
            budget=480,
            client=client,
            model="small",
            messages=messages,
            tools=tools,
            transcript=transcript,
            agent="orchestrator",
        )
        self.assertIsNone(url)
        self.assertEqual(reply, short_reply)
        self.assertTrue(doc.is_empty())
        paste.assert_not_awaited()
        self.assertEqual(len(client.requests), 1)
        tightened_events = [e for e in transcript.events if e.get("kind") == "overflow_tightened"]
        self.assertEqual(len(tightened_events), 1)

    async def test_overflow_falls_back_to_raw_paste_if_model_skips_document_tool(self) -> None:
        doc = DraftDocument()
        tools = [make_document_tool(doc, agent="orchestrator")]
        paste = mock.AsyncMock(return_value="https://bin.example/raw-fallback")
        essay = ("Plain chat text that overflows even when the model ignores document. " * 10).strip()
        client = ScriptedClient([
            text(essay),
            text("Short summary: https://bin.example/raw-fallback"),
        ])
        messages = [{"role": "assistant", "content": essay}]

        reply, url = await finalize_document_reply(
            doc=doc,
            reply=essay,
            paste=paste,
            fallback_title="!ask: raw fallback",
            budget=480,
            client=client,
            model="small",
            messages=messages,
            tools=tools,
        )
        self.assertEqual(url, "https://bin.example/raw-fallback")
        self.assertEqual(reply, "Short summary: https://bin.example/raw-fallback")
        paste.assert_awaited_once_with("!ask: raw fallback", essay, True)
        self.assertEqual(len(client.requests), 2)

    async def test_overflow_on_resumed_thread_with_unchanged_old_doc_formats_new_doc(self) -> None:
        doc = DraftDocument()
        __ = doc.write("# Old Resting Guide\n\nEarlier turn.", title="Old Resting Guide", agent="orchestrator")
        doc.published_url = "https://bin.example/old-doc"
        doc.published_version = doc.version
        tools = [make_document_tool(doc, agent="orchestrator")]
        paste = mock.AsyncMock(return_value="https://bin.example/new-exp")
        essay = ("Long follow-up reply about how EXP multipliers stack together. " * 11).strip()
        new_md = "# How EXP Gains Stack\n\n## Formula\n\n- Additive stack then damped."
        client = ScriptedClient([
            calls(("document", {"action": "write", "title": "How EXP Gains Stack", "content": new_md})),
            text(f"Boosts add, then damp; tower multiplies on top. {DOCUMENT_URL_PLACEHOLDER}"),
        ])
        messages = [{"role": "assistant", "content": essay}]

        reply, url = await finalize_document_reply(
            doc=doc,
            reply=essay,
            paste=paste,
            fallback_title="!ask: tell me how exp gains stack",
            budget=480,
            client=client,
            model="small",
            messages=messages,
            tools=tools,
        )
        self.assertEqual(url, "https://bin.example/new-exp")
        self.assertEqual(reply, "Boosts add, then damp; tower multiplies on top. https://bin.example/new-exp")
        paste.assert_awaited_once_with("How EXP Gains Stack", new_md, True)
        self.assertEqual(doc.published_url, "https://bin.example/new-exp")
        self.assertEqual(doc.published_version, doc.version)


class AgentDocumentIntegrationTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.kb_root = Path(self.tmp.name) / "kb"
        self.kb_root.mkdir()
        _write_note(self.kb_root, "game/dungeons.md", "Dungeon Loot", "How dungeon loot works.", "Each boss rolls 3x.")
        self.kb = KBStore(self.kb_root)
        (self.kb_root / "INDEX.md").write_text(KBStore.build_index(self.kb.list_notes_sync()), encoding="utf-8")

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_orchestrator_can_write_and_edit_and_uploads_only_at_end(self) -> None:
        paste = mock.AsyncMock(return_value="https://bin.example/final")
        upload_count_during_loop: list[int] = []

        client = ScriptedClient([
            calls(("document", {"action": "write", "title": "Items", "content": "# Items\n\n- Sword"})),
            calls(
                ("document", {"action": "edit", "old_text": "- Sword", "new_text": "- Sword\n- Shield"}),
                ("document", {"action": "edit", "old_text": "- Sword", "new_text": "- Iron Sword"}),
            ),
            lambda _msgs: (upload_count_during_loop.append(paste.await_count) or text(f"Full list: {DOCUMENT_URL_PLACEHOLDER}")),
        ])
        orch = Orchestrator(client, "small", self.kb, paste=paste)
        result = await orch.ask(CTX, "list items", Transcript(None, "ask"))
        self.assertEqual(upload_count_during_loop, [0], "Must not upload until final reply is ready")
        paste.assert_awaited_once()
        title, content, is_md = paste.await_args.args
        self.assertEqual(title, "Items")
        self.assertTrue(is_md)
        self.assertIn("- Iron Sword", content)
        self.assertIn("- Shield", content)
        self.assertEqual(result.paste_url, "https://bin.example/final")
        self.assertEqual(result.reply, "Full list: https://bin.example/final")

    async def test_orchestrator_clear_or_error_never_uploads(self) -> None:
        paste = mock.AsyncMock(return_value="https://bin.example/nope")
        client = ScriptedClient([
            calls(("document", {"action": "write", "title": "Draft", "content": "Lots of text"})),
            calls(("document", {"action": "clear"})),
            text("Actually it fits right here!"),
        ])
        orch = Orchestrator(client, "small", self.kb, paste=paste)
        result = await orch.ask(CTX, "short question", Transcript(None, "ask"))
        self.assertIsNone(result.paste_url)
        self.assertEqual(result.reply, "Actually it fits right here!")
        paste.assert_not_awaited()

        # Error mid-session also never uploads.
        def fail_step(_msgs: list[dict]) -> object:
            raise AiClientError("boom")

        client_err = ScriptedClient([
            calls(("document", {"action": "write", "title": "Draft", "content": "Unfinished"})),
            fail_step,
        ])
        orch_err = Orchestrator(client_err, "small", self.kb, paste=paste)
        with self.assertRaises(AiClientError):
            __ = await orch_err.ask(CTX, "boom", Transcript(None, "ask"))
        paste.assert_not_awaited()

    async def test_data_agent_and_orchestrator_collaborate_on_shared_document(self) -> None:
        paste = mock.AsyncMock(return_value="https://bin.example/shared")
        client = ScriptedClient({
            "small": [
                calls(("document", {"action": "write", "title": "Gear Report", "content": "# Gear Report\n\nIntro."})),
                calls(("delegate_task", {"agent": "data", "title": "Mining gear table",
                                         "task": "Add the mining gear table to the document.",
                                         "mode": "wait"})),
                calls(("document", {"action": "read"})),
                calls(("document", {"action": "edit", "old_text": "Intro.", "new_text": "Verified live gear:"})),
                text(f"Check the full mining gear table: {DOCUMENT_URL_PLACEHOLDER}"),
            ],
            "tiny": [
                calls(("document", {"action": "read"})),
                calls(("document", {
                    "action": "edit",
                    "old_text": "Intro.",
                    "new_text": "Intro.\n\n| Item | Mining |\n| --- | --- |\n| Dragon Helm | +15% |",
                })),
                text("Added the mining gear table to the draft document."),
            ],
        })
        data_agent = DataAgent(client, "tiny", GlobalContext())
        orch = Orchestrator(client, "small", self.kb, data_agent=data_agent, paste=paste)
        result = await orch.ask(CTX, "make a mining gear report", Transcript(None, "ask"))

        # DataAgent saw document metadata in trusted message and had the document tool.
        data_reqs = [r for r in client.requests if r["model"] == "tiny"]
        self.assertIn("document", data_reqs[0]["tools"])
        data_meta = json.loads(data_reqs[0]["messages"][1]["content"].split("\n", 1)[1])
        self.assertTrue(data_meta["document"]["exists"])
        self.assertEqual(data_meta["document"]["title"], "Gear Report")

        # Orchestrator saw the document_updated flag from the wait-mode delegate.
        orch_reqs = [r for r in client.requests if r["model"] == "small"]
        delegate_result = json.loads(orch_reqs[2]["messages"][-1]["content"])
        self.assertTrue(delegate_result["document_updated"])

        # Single final upload combines Orchestrator + DataAgent edits.
        paste.assert_awaited_once()
        title, content, is_md = paste.await_args.args
        self.assertEqual(title, "Gear Report")
        self.assertTrue(is_md)
        self.assertIn("Verified live gear:", content)
        self.assertIn("| Dragon Helm | +15% |", content)
        self.assertEqual(result.paste_url, "https://bin.example/shared")
        self.assertEqual(result.reply, "Check the full mining gear table: https://bin.example/shared")

    async def test_data_agent_cancel_rolls_back_partial_document_edit(self) -> None:
        paste = mock.AsyncMock(return_value="https://bin.example/steered")
        data_wrote = asyncio.Event()
        release_data = asyncio.Event()

        async def slow_data_step(_msgs: list[dict]) -> object:
            data_wrote.set()
            await release_data.wait()
            return text("never reached")

        client = ScriptedClient({
            "small": [
                calls(("document", {"action": "write", "title": "Base", "content": "Base content"})),
                calls(("delegate_task", {"agent": "data", "title": "Huge table",
                                         "task": "fetch the huge mining table", "mode": "wait"})),
                calls(("task_cancel", {"task_id": "t1", "reason": "caller changed their mind"})),
                calls(("document", {"action": "read"})),
                calls(("document", {"action": "clear"})),
                text("Got it, skipping the table — Mining is Lv 50."),
            ],
            "tiny": [
                calls(("document", {"action": "edit", "old_text": "Base content",
                                    "new_text": "Base content\n\nPartial stale table"})),
                slow_data_step,
            ],
        })
        data_agent = DataAgent(client, "tiny", GlobalContext())
        orch = Orchestrator(client, "small", self.kb, data_agent=data_agent, paste=paste)
        session = AskSession(CTX, initial_question="fetch huge table")

        async def steer_once_data_wrote() -> None:
            await data_wrote.wait()
            __ = session.steer("actually never mind the table, just give my mining level")

        steer_task = asyncio.create_task(steer_once_data_wrote())
        result = await orch.ask(CTX, "fetch huge table", Transcript(None, "ask"), session=session)
        await steer_task

        # The steer interrupted the wait, the model cancelled the child, and the
        # data child's partial document edit was rolled back before the read.
        delegate_result = client.tool_results(4)[0]
        self.assertEqual(delegate_result["status"], "running")
        self.assertEqual(delegate_result["interrupted_by"], "steer")
        cancel_result = client.tool_results(5)[0]
        self.assertTrue(cancel_result["cancelled"])
        self.assertEqual(cancel_result["cancelled_tasks"], ["t1"])
        read_tool_msg = client.tool_results(6)[0]
        self.assertEqual(read_tool_msg["content"], "1: Base content")
        self.assertNotIn("Partial stale table", read_tool_msg["content"])

        self.assertIsNone(result.paste_url)
        self.assertEqual(result.reply, "Got it, skipping the table — Mining is Lv 50.")
        paste.assert_not_awaited()

    async def test_researcher_deferred_document_and_cancel_zero_upload(self) -> None:
        await self.kb.ensure_repo()
        repo_dir = Path(self.tmp.name) / "ravennest"
        repo_dir.mkdir()
        (repo_dir / "Loot.cs").write_text("public class Loot { int Rolls = 3; }\n", encoding="utf-8")
        sandbox = SourceSandbox.from_paths(ravennest=repo_dir)
        paste = mock.AsyncMock(return_value="https://bin.example/res1")

        client = ScriptedClient([
            calls(("src_read", {"repo": "ravennest", "path": "Loot.cs"})),
            calls(("document", {"action": "write", "title": "Dungeon Loot Table", "content": "# Loot\n\n| Boss | Rolls |\n| --- | --- |\n| All | 2 |"})),
            calls(("document", {"action": "edit", "old_text": "| All | 2 |", "new_text": "| All | 3 |"})),
            calls(("kb_write_note", {
                "path": "game/loot.md",
                "title": "Loot",
                "summary": "Boss loot rolls.",
                "body": "Each boss rolls 3 times.",
                "sources": ["ravennest:Loot.cs"],
                "commit_message": "kb: add loot",
            })),
            text(f"Each boss rolls 3 times. Full table: {DOCUMENT_URL_PLACEHOLDER}"),
        ])
        researcher = CodeResearcher(client, "big", self.kb, sandbox, paste=paste)
        job = ResearchJob(
            id="job-doc",
            topic="dungeon loot table",
            reason="user asked",
            existing_note_path=None,
            requesters=[Requester(CTX, "dungeon loot table", None, "sess-1")],
            key="dungeon loot table",
            created=0.0,
        )
        answer = await researcher.run(job)
        self.assertEqual(answer, "Each boss rolls 3 times. Full table: https://bin.example/res1")
        paste.assert_awaited_once()
        self.assertIn("| All | 3 |", paste.await_args.args[1])
        # The prompt must show the placeholder as written: str.format once turned it into
        # `{document_url}`, which the model copied into chat next to the link.
        system_prompt = client.requests[0]["messages"][0]["content"]
        self.assertIn("{{document_url}}", system_prompt)
        self.assertNotIn("{repos}", system_prompt)

        # Cancelled researcher job never uploads even if it drafted a document.
        paste_cancel = mock.AsyncMock(return_value="https://bin.example/never")
        drafted = asyncio.Event()
        hold = asyncio.Event()

        async def wait_forever(_msgs: list[dict]) -> object:
            drafted.set()
            await hold.wait()
            return text("unreachable")

        client_cancel = ScriptedClient([
            calls(("document", {"action": "write", "title": "WIP", "content": "Work in progress"})),
            wait_forever,
        ])
        researcher_cancel = CodeResearcher(client_cancel, "big", self.kb, sandbox, paste=paste_cancel)
        task = asyncio.create_task(researcher_cancel.run(job))
        await drafted.wait()
        __ = task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            __ = await task
        paste_cancel.assert_not_awaited()


WIDGET_HTML = "<p id=out></p><script>out.textContent = rfColor('--text')</script>"


class DraftWidgetTests(unittest.TestCase):
    def test_write_edit_read_remove(self) -> None:
        doc = DraftDocument()
        res = doc.write_widget("calc", WIDGET_HTML, title="Calc", height=5000, libs=["chart", "nope"],
                               agent="orchestrator")
        self.assertTrue(res["created"])
        self.assertFalse(res["placed"])
        self.assertEqual(res["height"], 2400)
        self.assertEqual(res["libs"], ["chart"])
        self.assertFalse(doc.is_empty(), "a widget alone makes the document non-empty")
        __ = doc.write("Intro\n\n::widget[calc]", title="T")
        self.assertTrue(doc.read_widget()["widgets"][0]["placed"])
        res = doc.edit_widget("calc", old_text="--text", new_text="--muted", title="Calc 2")
        self.assertEqual(res["replacements"], 1)
        self.assertEqual(doc.read_widget("calc")["title"], "Calc 2")
        self.assertIn("--muted", doc.read_widget("calc")["html"])
        res = doc.write_widget("calc", "<p>new</p>")
        self.assertFalse(res["created"])
        self.assertEqual(doc.read_widget("calc")["title"], "Calc 2", "a rewrite keeps the title")
        res = doc.remove_widget("calc")
        self.assertIn("::widget[calc]", res["note"])
        self.assertEqual(doc.widgets, ())
        for bad in (lambda: doc.read_widget("calc"), lambda: doc.remove_widget("calc"),
                    lambda: doc.edit_widget("calc", title="x"), lambda: doc.write_widget("Bad Id", "x"),
                    lambda: doc.write_widget("ok", "   ")):
            with self.assertRaises(ToolError):
                bad()

    def test_limits(self) -> None:
        doc = DraftDocument()
        for i in range(MAX_WIDGETS):
            __ = doc.write_widget(f"w{i}", "<p>x</p>")
        with self.assertRaises(ToolError):
            __ = doc.write_widget("extra", "<p>x</p>")
        __ = doc.write_widget("w0", "<p>replacing is fine</p>")
        with self.assertRaises(ToolError):
            __ = doc.write_widget("w1", "x" * (MAX_WIDGET_HTML_BYTES + 1))
        big = DraftDocument()
        __ = big.write("x" * (MAX_DOCUMENT_BYTES - 10))
        for i in range(4):
            __ = big.write_widget(f"w{i}", "y" * MAX_WIDGET_HTML_BYTES)
        with self.assertRaises(ToolError):
            __ = big.write_widget("w4", "y" * MAX_WIDGET_HTML_BYTES)
        self.assertLessEqual(big.byte_size(), MAX_COMBINED_BYTES)

    def test_state_snapshot_and_clear(self) -> None:
        doc = DraftDocument()
        __ = doc.write("# Doc", title="T")
        __ = doc.write_widget("calc", WIDGET_HTML, title="Calc", libs=["katex"])
        doc.mark_published("rf.example/d/0123456789abcdef", "0123456789abcdef", doc.version)
        restored = DraftDocument.from_state(json.loads(json.dumps(doc.to_state())))
        self.assertEqual(restored.widgets, doc.widgets)
        self.assertEqual(restored.published_doc_id, "0123456789abcdef")
        self.assertTrue(restored.unchanged_since_publish())
        legacy = DraftDocument.from_state({"title": "Old", "content": "body", "version": 2})
        self.assertEqual(legacy.widgets, ())

        snap = doc.snapshot()
        __ = doc.write_widget("other", "<p>x</p>", edit_token="tok")
        self.assertTrue(doc.restore_if_token(snap, "tok"))
        self.assertEqual([w.id for w in doc.widgets], ["calc"])

        __ = doc.clear()
        self.assertTrue(doc.is_empty())
        self.assertEqual(doc.widgets, ())
        self.assertIsNone(doc.published_doc_id)

    def test_adopt_widgets(self) -> None:
        child = DraftDocument()
        __ = child.write_widget("calc", "<p>child</p>")
        __ = child.write_widget("chart", "<p>chart</p>")
        parent = DraftDocument()
        __ = parent.write_widget("calc", "<p>parent</p>")
        self.assertEqual(parent.adopt_widgets(child.widgets, agent="researcher"), ["chart"])
        self.assertEqual(parent.read_widget("calc")["html"], "<p>parent</p>")

    def test_widget_tool(self) -> None:
        doc = DraftDocument()
        tools = make_document_tools(doc, agent="orchestrator", site_docs=True)
        self.assertEqual([t.name for t in tools], ["document", "document_widget"])
        self.assertEqual([t.name for t in make_document_tools(doc, agent="orchestrator")], ["document"])
        widget_tool = tools[1]
        res = asyncio.run(widget_tool.handler(action="write", id="calc", html="<div style='height:100vh'></div>"))
        self.assertIn("::widget[calc]", res["note"])
        self.assertTrue(any("100vh" in w for w in res["warnings"]))
        self.assertEqual(asyncio.run(widget_tool.handler(action="read"))["widgets"][0]["id"], "calc")
        with self.assertRaises(ToolError):
            asyncio.run(widget_tool.handler(action="write"))
        with self.assertRaises(ToolError):
            asyncio.run(widget_tool.handler(action="explode", id="calc"))


class SiteMarkdownLintTests(unittest.TestCase):
    def test_clean_site_markdown(self) -> None:
        content = (
            "# Title\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n\n- [x] done\n\n~~old~~ It costs $5 or $10.\n\n"
            "$x^2$ and $$\\frac{a}{b}$$\n\n```mermaid\nflowchart TD\n  A[\"Start (here)\"] --> B\n```\n\n"
            "```chart\n{\"type\": \"bar\", \"labels\": [\"a\"], \"datasets\": [{\"data\": [1]}]}\n```\n\n"
            "::widget[calc]\n\n```html\n<b>code is fine</b>\n```\n"
        )
        self.assertEqual(lint_site_markdown(content, ["calc"]), [])

    def test_warnings(self) -> None:
        cases = {
            "::widget[nope]": "doesn't match a widget",
            "Try ::widget[calc] here": "line of its own",
            "$$x": "odd number of $$",
            "So $ x + 1 $ is": "spaces just inside",
            "<b>bold</b>": "Raw HTML",
            "```chart\n{\"type\": \"bubble\"}\n```": "won't draw",
            "```mermaid\nA --> B\n```": "",
            "```python\nx = 1": "never closed",
        }
        for content, expected in cases.items():
            warnings = lint_site_markdown(content, ["calc"])
            if expected:
                self.assertTrue(any(expected in w for w in warnings), (content, warnings))
            else:
                self.assertTrue(warnings, content)

    def test_widget_html_lint(self) -> None:
        self.assertEqual(lint_widget_html(WIDGET_HTML), [])
        cases = {
            "<script>fetch('/x')</script>": "network",
            "<img src='https://e.com/a.png'>": "network",
            "<div style='height: 100%'></div>": "100vh",
            "<script>alert(1)</script>": "alert()",
            "<script>localStorage.x = 1</script>": "localStorage",
            "<script>new Chart(c, {})</script>": "\"chart\"",
            "<html><body>x</body></html>": "page shell",
            "<script>let x": "isn't closed",
        }
        for html, expected in cases.items():
            warnings = lint_widget_html(html)
            self.assertTrue(any(expected in w for w in warnings), (html, warnings))
        self.assertEqual(lint_widget_html("<script>new Chart(c, {})</script>", ["chart"]), [])

    def test_mermaid_horizontal_width_hint(self) -> None:
        short_lr = "```mermaid\nflowchart LR\n  A --> B --> C --> D\n```"
        self.assertEqual(lint_site_markdown(short_lr), [])

        tall_td = "```mermaid\nflowchart TD\n  A --> B --> C --> D --> E --> F --> G\n```"
        self.assertEqual(lint_site_markdown(tall_td), [])

        wide_lr = (
            "```mermaid\nflowchart LR\n"
            "  A[\"Start\"] --> B[\"0-5 min\"] --> C[\"5 min\"] --> D[\"10 min\"] --> E{\"Dead?\"}\n"
            "  E -->|yes| F[\"Win\"]\n"
            "  E -->|no| G[\"Lost\"]\n"
            "```"
        )
        warnings = lint_site_markdown(wide_lr)
        self.assertTrue(any("flowchart TD" in w and "7 nodes" in w for w in warnings), warnings)

    def test_guides(self) -> None:
        self.assertEqual(markdown_guide(False), BORKEDBIN_MARKDOWN_GUIDE)
        self.assertIn("mermaid", markdown_guide(True))
        self.assertIn("flowchart TD", markdown_guide(True))
        self.assertIn("::widget[", markdown_guide(True))


class SitePublishTests(AsyncTestCase):
    async def finalize(self, doc: DraftDocument, publish, paste=None, reply: str = f"See {DOCUMENT_URL_PLACEHOLDER}"):
        return await finalize_document_reply(
            doc=doc, reply=reply, paste=paste, publish=publish, fallback_title="!ask: q", budget=480,
            client=ScriptedClient([]), model="small", messages=[], transcript=Transcript(None, "ask"),
            agent="orchestrator",
        )

    async def test_publishes_whole_draft_and_updates_in_place(self) -> None:
        seen: list[DocumentPublication] = []

        async def publish(pub: DocumentPublication) -> tuple[str, str | None]:
            seen.append(pub)
            return "rf.example/d/0123456789abcdef", "0123456789abcdef"

        paste = mock.AsyncMock(return_value="https://bin.example/x")
        doc = DraftDocument()
        __ = doc.write("# Doc\n\n::widget[calc]", title="Doc")
        __ = doc.write_widget("calc", "<p>x</p>")
        reply, url = await self.finalize(doc, publish, paste)
        self.assertEqual(reply, "See rf.example/d/0123456789abcdef")
        self.assertEqual(url, "rf.example/d/0123456789abcdef")
        self.assertEqual(seen[0].doc_id, None)
        self.assertEqual([w.id for w in seen[0].widgets], ["calc"])
        self.assertEqual(seen[0].title, "Doc")
        paste.assert_not_awaited()

        # Unchanged: no new publish, same link.
        reply, url = await self.finalize(doc, publish, paste)
        self.assertEqual(len(seen), 1)
        self.assertEqual(reply, "See rf.example/d/0123456789abcdef")

        # Edited: published again under the same id.
        __ = doc.edit(old_text="# Doc", new_text="# Doc v2")
        __ = await self.finalize(doc, publish, paste)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[1].doc_id, "0123456789abcdef")
        self.assertIn("# Doc v2", seen[1].markdown)

    async def test_fallback_keeps_the_site_id(self) -> None:
        doc = DraftDocument()
        __ = doc.write("body", title="T")
        doc.mark_published("rf.example/d/0123456789abcdef", "0123456789abcdef", doc.version)
        __ = doc.edit(old_text="body", new_text="body 2")
        publish = mock.AsyncMock(return_value=("https://bin.example/fallback", None))
        reply, url = await self.finalize(doc, publish)
        self.assertEqual(url, "https://bin.example/fallback")
        self.assertEqual(doc.published_doc_id, "0123456789abcdef")

    async def test_publish_failure(self) -> None:
        doc = DraftDocument()
        __ = doc.write("body", title="T")
        reply, url = await self.finalize(doc, mock.AsyncMock(return_value=None))
        self.assertIsNone(url)
        self.assertIn("couldn't upload", reply)

    async def test_service_publish_and_site_paste(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DocumentStore(tmp)
            paste = mock.AsyncMock(return_value="https://bin.example/fallback")
            fake = SimpleNamespace(doc_store=store, paste=paste,
                                   settings=SimpleNamespace(site_link_base="https://rf.example"))
            fake.doc_url = lambda doc_id: AiHelpService.doc_url(fake, doc_id)
            doc = DraftDocument()
            __ = doc.write("# Hi", title="Hi")
            __ = doc.write_widget("calc", "<p>x</p>")
            url, doc_id = await AiHelpService.publish_document(fake, doc.publication("Hi"))
            self.assertEqual(url, f"https://rf.example/d/{doc_id}")
            saved = store.load(doc_id)
            self.assertEqual(saved.markdown, "# Hi")
            self.assertEqual([w.id for w in saved.widgets], ["calc"])
            doc.mark_published(url, doc_id, doc.version)
            __ = doc.edit(old_text="# Hi", new_text="# Hello")
            url2, doc_id2 = await AiHelpService.publish_document(fake, doc.publication("Hi"))
            self.assertEqual((url2, doc_id2), (url, doc_id))
            self.assertEqual(store.load(doc_id).revision, 2)

            link = await AiHelpService.site_paste(fake, "Overflow", "long answer")
            self.assertTrue(link.startswith("https://rf.example/d/"))
            paste.assert_not_awaited()

            with mock.patch.object(store, "save", side_effect=OSError("disk full")), self.assertLogs(level="ERROR"):
                self.assertEqual(await AiHelpService.publish_document(fake, doc.publication("Hi")),
                                 ("https://bin.example/fallback", None))
            paste.assert_awaited_once_with("Hi", "# Hello", True)


class SectionLinkTests(AsyncTestCase):
    URL = "rf.example/d/0123456789abcdef"

    def site_doc(self) -> DraftDocument:
        doc = DraftDocument()
        __ = doc.write("# Guide\n\n## Tower ranks\n\ntext\n\n## Gear\n\nmore\n", title="Guide")
        return doc

    def test_resolve_keeps_known_sections_only(self) -> None:
        ranks = document_sections("## Tower ranks")[0].anchor
        text, dropped = resolve_document_url(
            f"Ranks: {{{{document_url#{ranks.upper()}}}}} and {{{{ document_url # zzzz }}}} or {{document_url}}",
            self.URL, {ranks},
        )
        self.assertEqual(text, f"Ranks: {self.URL}#{ranks} and {self.URL} or {self.URL}")
        self.assertEqual(dropped, ["zzzz"])
        self.assertEqual(strip_document_placeholder(f"See {{{{document_url#{ranks}}}}}."), "See.")

    def test_url_anchors_only_for_the_site_page(self) -> None:
        doc = self.site_doc()
        self.assertEqual(doc.url_anchors(self.URL), frozenset())
        doc.mark_published(self.URL, "0123456789abcdef", doc.version)
        self.assertEqual(doc.url_anchors(self.URL), section_anchors(doc.content))
        self.assertEqual(doc.url_anchors("https://bin.example/x"), frozenset())

    async def test_tool_lists_sections_for_site_documents(self) -> None:
        doc = DraftDocument()
        site_tool = make_document_tool(doc, agent="orchestrator", site_docs=True)
        res = await site_tool.handler(action="write", content="# A\n\n## B\n", title="T")
        self.assertEqual(res["sections"], [
            {"line": 1, "heading": "A", "anchor": document_sections("# A")[0].anchor},
            {"line": 3, "heading": "B", "anchor": document_sections("## B")[0].anchor},
        ])
        self.assertIn("sections", await site_tool.handler(action="read"))
        self.assertIn("sections", await site_tool.handler(action="edit", old_text="## B", new_text="## C"))
        bin_tool = make_document_tool(doc, agent="orchestrator")
        self.assertNotIn("sections", await bin_tool.handler(action="read"))

    async def test_published_reply_links_the_section(self) -> None:
        async def publish(pub: DocumentPublication) -> tuple[str, str | None]:
            return self.URL, "0123456789abcdef"

        doc = self.site_doc()
        gear = document_sections("## Gear")[0].anchor
        transcript = Transcript(None, "ask")
        reply = f"Gear tips: {{{{document_url#{gear}}}}}, missing: {{{{document_url#qqqq}}}}"
        with mock.patch.object(transcript, "event") as event:
            final, url = await finalize_document_reply(
                doc=doc, reply=reply, paste=None, publish=publish, fallback_title="q", budget=480,
                client=ScriptedClient([]), model="small", messages=[], transcript=transcript, agent="orchestrator",
            )
        self.assertEqual(url, self.URL)
        self.assertEqual(final, f"Gear tips: {self.URL}#{gear}, missing: {self.URL}")
        event.assert_any_call("document_anchor_missing", agent="orchestrator", anchors=["qqqq"])
        # Unchanged since: the same link, section and all.
        again, _ = await finalize_document_reply(
            doc=doc, reply=f"Again {{{{document_url#{gear}}}}}", paste=None, publish=publish, fallback_title="q",
            budget=480, client=ScriptedClient([]), model="small", messages=[], transcript=None,
            agent="orchestrator",
        )
        self.assertEqual(again, f"Again {self.URL}#{gear}")

    def test_trimmed_reply_keeps_the_section_link(self) -> None:
        link = f"{self.URL}#k3fa"
        text = "A long headline. " * 20 + link
        fitted = fit_reply_with_url(text, self.URL, 120)
        self.assertTrue(fitted.endswith(link), fitted)
        self.assertEqual(fitted.count("#k3fa"), 1)
        self.assertLessEqual(len(fitted), 120)


class SiteDocumentAgentTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.kb_root = Path(self.tmp.name) / "kb"
        self.kb_root.mkdir()
        _write_note(self.kb_root, "game/dungeons.md", "Dungeon Loot", "How dungeon loot works.", "Each boss rolls 3x.")
        self.kb = KBStore(self.kb_root)
        (self.kb_root / "INDEX.md").write_text(KBStore.build_index(self.kb.list_notes_sync()), encoding="utf-8")

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_orchestrator_site_documents(self) -> None:
        publish = mock.AsyncMock(return_value=("rf.example/d/0123456789abcdef", "0123456789abcdef"))
        paste = mock.AsyncMock(return_value="https://bin.example/x")
        client = ScriptedClient([
            calls(("document", {"action": "write", "title": "Calc", "content": "# Calc\n\n::widget[exp]"})),
            calls(("document_widget", {"action": "write", "id": "exp", "html": "<p>x</p>", "title": "Exp"})),
            text(f"Try it: {DOCUMENT_URL_PLACEHOLDER}"),
        ])
        orch = Orchestrator(client, "small", self.kb, paste=paste, publish_document=publish)
        result = await orch.ask(CTX, "make a calculator", Transcript(None, "ask"))
        self.assertEqual(result.reply, "Try it: rf.example/d/0123456789abcdef")
        self.assertEqual(result.document_widgets[0]["id"], "exp")
        pub = publish.await_args.args[0]
        self.assertEqual([w.id for w in pub.widgets], ["exp"])
        paste.assert_not_awaited()
        self.assertIn("document_widget", client.requests[0]["tools"])
        system = client.requests[0]["messages"][0]["content"]
        self.assertIn("::widget[", system)
        self.assertNotIn(BORKEDBIN_MARKDOWN_GUIDE, system)

        plain = ScriptedClient([text("Hi")])
        __ = await Orchestrator(plain, "small", self.kb, paste=paste).ask(CTX, "hi", Transcript(None, "ask"))
        self.assertNotIn("document_widget", plain.requests[0]["tools"])
        self.assertIn(BORKEDBIN_MARKDOWN_GUIDE, plain.requests[0]["messages"][0]["content"])

    async def test_data_agent_gets_the_widget_tool_only_for_site_docs(self) -> None:
        doc = DraftDocument()
        site = DataAgent(None, "tiny", GlobalContext(), site_docs=True)
        plain = DataAgent(None, "tiny", GlobalContext())
        self.assertIn("document_widget", [t.name for t in site.tools(CTX, None, document=doc)])
        self.assertNotIn("document_widget", [t.name for t in plain.tools(CTX, None, document=doc)])
        self.assertNotIn(BORKEDBIN_MARKDOWN_GUIDE, site._system_prompt)
        self.assertIn(BORKEDBIN_MARKDOWN_GUIDE, plain._system_prompt)

    async def test_researcher_hands_widgets_to_the_parent(self) -> None:
        record = SubagentRecord(task_id="t1", agent="researcher", title="Loot", task="t", state="completed",
                                summary="Done.", draft_title="Loot", draft_content="# Loot",
                                draft_widgets=["calc"], skipped_widgets=["taken"])
        notice = format_completion_notice(record)
        self.assertIn("added to the shared document: calc", notice)
        self.assertIn("couldn't be added", notice)
        self.assertIn("taken", notice)


class SiteDocumentRecordTests(unittest.TestCase):
    def test_digest_keeps_widgets_and_redacts_them(self) -> None:
        digest = SessionDigest(
            session_id="s1", trigger="ask", started_at="", finished_at="", caller_user_id="1",
            document_content="# Doc", has_private_caller_data=True,
            document_widgets=[{"id": "calc", "title": "Calc", "height": 300, "libs": ["chart"],
                               "html": "x" * 40_000}],
        )
        event = json.loads(json.dumps(digest.to_event()))
        self.assertEqual(len(event["document_widgets"][0]["html"]), 32 * 1024)
        back = SessionDigest.from_event(event)
        self.assertEqual(back.document_widgets[0]["id"], "calc")
        self.assertEqual(SessionDigest.from_event({}).document_widgets, [])
        self.assertEqual(back.redacted_for("2").document_widgets, [])
        self.assertEqual(back.redacted_for("1").document_widgets[0]["id"], "calc")

    def test_transcript_descriptions(self) -> None:
        def call(action: str, **args) -> ToolCall:
            return ToolCall(tool="document_widget", arguments={"action": action, **args}, start=0.0)

        self.assertEqual(describe_run([call("write", id="calc", title="Exp calc")], {}, {}),
                         'Built widget "Exp calc"')
        self.assertEqual(describe_run([call("edit", id="calc")], {}, {}), 'Updated widget "calc"')
        self.assertEqual(describe_run([call("remove", id="calc")], {}, {}), 'Deleted widget "calc"')
        self.assertEqual(describe_run([call("read")], {}, {}), "Checked document widgets")
        self.assertEqual(describe_run([call("odd")], {}, {}), "Updated document widgets")


if __name__ == "__main__":
    unittest.main()
