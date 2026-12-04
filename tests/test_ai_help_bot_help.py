"""Run with: python -m unittest tests.test_ai_help_bot_help

The live bot helptext store (`BotHelpStore`) and its wiring into the Chat
Orchestrator: the categorized index, exact command/category reads, keyword
search, and the `bot_help_read` / `bot_help_search` tools.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bot.ai_help.client import ToolError
from bot.ai_help.help_store import BotHelpStore
from bot.ai_help.kb import KBStore, dump_note
from bot.ai_help.orchestrator import Orchestrator
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import AskContext
from bot.commands.checks import MinPermissionLevel
from bot.commands.cog import Cog
from bot.commands.decorators import checks, command, parameter
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import UserRole
from bot.commands.event_manager import EventManager
from bot.commands.global_context import GlobalContext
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


class SamplePublicCog(Cog):
    help_doc = """
    Sample feature guide: explains the alpha workflow end to end,
    including how the scroll queue decides priority.
    """

    @command(name="alpha", aliases=["al"])
    @parameter("target", help="The target town or player to inspect.")
    async def alpha(self, ctx, target: str):
        """Run the alpha action against a target.

        Longer description that also mentions the scroll queue.
        """

    @command(name="secret", hidden=True)
    async def secret(self, ctx):
        """Hidden command."""


class SampleModCog(Cog):
    @command(name="nuke", aliases=["wipe"])
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    @parameter("confirm", aliases=["y"], help="Confirm the reset.")
    async def nuke(self, ctx, *, confirm: bool = False):
        """Reset everything."""

    @command(name="town status", aliases=["full status"])
    async def town_status(self, ctx):
        """A command with a multi-word name."""


class LateCog(Cog):
    @command(name="late")
    async def late(self, ctx):
        """A command registered after the store was built."""


def write_note(root: Path, path: str, title: str, summary: str, body: str) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(dump_note({"title": title, "summary": summary}, body), encoding="utf-8")


class BotHelpStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.event_manager = EventManager(GlobalContext())
        self.event_manager.add_dispatcher(CommandDispatcher())
        await self.event_manager.add_cog(SamplePublicCog)
        await self.event_manager.add_cog(SampleModCog)
        self.store = BotHelpStore(self.event_manager)

    async def test_index_text_lists_categories_guides_and_sorted_commands(self) -> None:
        out = self.store.index_text()
        self.assertEqual(out.splitlines(), [
            "- **SampleMod**: `nuke`, `town status`",
            "- **SamplePublic** [has guide]: `alpha`",
        ])

    async def test_index_text_excludes_hidden_commands(self) -> None:
        self.assertNotIn("secret", self.store.index_text())

    async def test_index_text_without_commands(self) -> None:
        store = BotHelpStore(EventManager(GlobalContext()))
        self.assertEqual(store.index_text(), "_No bot commands registered._")

    async def test_index_text_reflects_cogs_added_after_construction(self) -> None:
        await self.event_manager.add_cog(LateCog)
        self.assertIn("`late`", self.store.index_text())

    async def test_read_exact_command_name_returns_full_block(self) -> None:
        out = self.store.read(commands=["alpha"])
        entry = out["commands"]["alpha"]
        self.assertEqual(entry["name"], "alpha")
        self.assertEqual(entry["category"], "SamplePublic")
        self.assertIn("### `!alpha <target: Text>`", entry["help"])
        self.assertIn("Run the alpha action against a target.", entry["help"])
        self.assertIn("- **Aliases:** `al`", entry["help"])
        self.assertIn("The target town or player to inspect.", entry["help"])

    async def test_read_accepts_aliases_prefix_and_case(self) -> None:
        out = self.store.read(commands=["!AL", "  Nuke "])
        self.assertEqual(out["commands"]["al"]["name"], "alpha")
        self.assertEqual(out["commands"]["nuke"]["name"], "nuke")

    async def test_read_multi_word_command_name(self) -> None:
        out = self.store.read(commands=["!town status", "full status"])
        self.assertEqual(out["commands"]["town status"]["name"], "town status")
        self.assertIn("### `!town status`", out["commands"]["full status"]["help"])

    async def test_read_unknown_or_hidden_command_returns_error(self) -> None:
        out = self.store.read(commands=["nope", "secret"])
        self.assertEqual(out["commands"]["nope"], {"error": "No such command"})
        self.assertEqual(out["commands"]["secret"], {"error": "No such command"})

    async def test_read_requires_commands_or_category(self) -> None:
        with self.assertRaises(ToolError):
            __ = self.store.read()

    async def test_read_rejects_more_than_five_commands(self) -> None:
        with self.assertRaises(ToolError):
            __ = self.store.read(commands=["a", "b", "c", "d", "e", "f"])

    async def test_read_category_returns_guide_and_summaries(self) -> None:
        out = self.store.read(category="SamplePublic")
        self.assertEqual(out["category"], "SamplePublic")
        self.assertIn("Sample feature guide", out["guide"])
        summary = out["commands"][0]
        self.assertEqual(summary["name"], "alpha")
        self.assertEqual(summary["aliases"], ["al"])
        self.assertEqual(summary["usage"], "!alpha <target: Text>")
        self.assertEqual(summary["short_help"], "Run the alpha action against a target.")
        self.assertIsNone(summary["limited_to"])

    async def test_read_category_keeps_permission_checks(self) -> None:
        out = self.store.read(category="mod")
        self.assertEqual(out["category"], "SampleMod")
        nuke = next(s for s in out["commands"] if s["name"] == "nuke")
        self.assertEqual(nuke["limited_to"], "Moderator")
        self.assertEqual(nuke["usage"], "!nuke (--confirm: Boolean)")

    async def test_read_category_cog_name_match(self) -> None:
        out = self.store.read(category="samplemodcog")
        self.assertEqual(out["category"], "SampleMod")

    async def test_read_unknown_or_ambiguous_category_raises(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            __ = self.store.read(category="nope")
        self.assertIn("SamplePublic", str(ctx.exception))
        with self.assertRaises(ToolError) as ctx:
            __ = self.store.read(category="sample")
        self.assertIn("Ambiguous", str(ctx.exception))

    async def test_read_category_include_commands_full_blocks(self) -> None:
        out = self.store.read(category="samplepublic", include_commands=True)
        self.assertEqual(len(out["commands"]), 1)
        self.assertIn("### `!alpha <target: Text>`", out["commands"][0])
        self.assertNotIn("truncated", out)

    async def test_read_category_include_commands_truncates_at_cap(self) -> None:
        full = self.store.read(category="samplemod", include_commands=True)
        self.assertNotIn("truncated", full)
        first_len = len(full["commands"][0])
        with mock.patch("bot.ai_help.help_store.MAX_CATEGORY_READ_CHARS", first_len):
            out = self.store.read(category="samplemod", include_commands=True)
        self.assertEqual(len(out["commands"]), 1)
        self.assertLessEqual(sum(len(block) for block in out["commands"]), first_len)
        self.assertTrue(out["truncated"])

    async def test_read_commands_and_category_together(self) -> None:
        out = self.store.read(commands=["alpha"], category="samplemod")
        self.assertEqual(out["commands"]["alpha"]["name"], "alpha")
        self.assertEqual(out["category"], "SampleMod")
        self.assertEqual(out["category_commands"][0]["name"], "nuke")

    async def test_search_exact_command_name_ranks_first(self) -> None:
        out = self.store.search("alpha")
        self.assertEqual(out["commands"][0]["name"], "alpha")
        self.assertEqual(out["commands"][0]["category"], "SamplePublic")
        self.assertGreater(out["commands"][0]["score"], out["categories"][0]["score"])

    async def test_search_matches_alias(self) -> None:
        out = self.store.search("al")
        self.assertEqual([c["name"] for c in out["commands"]], ["alpha"])

    async def test_search_ranks_description_and_param_help(self) -> None:
        out = self.store.search("confirm reset")
        self.assertEqual(out["commands"][0]["name"], "nuke")
        self.assertEqual(out["commands"][0]["limited_to"], "Moderator")

    async def test_search_matches_category_guide(self) -> None:
        out = self.store.search("scroll queue")
        self.assertEqual(out["categories"][0]["category"], "SamplePublic")
        self.assertTrue(out["categories"][0]["has_guide"])
        self.assertIn("scroll queue", out["categories"][0]["snippet"].lower())

    async def test_search_excludes_hidden_commands(self) -> None:
        out = self.store.search("secret")
        self.assertEqual(out["commands"], [])


class OrchestratorHelpStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.kb_root = Path(self.tmp.name) / "kb"
        write_note(self.kb_root, "bot/commands.md", "Bot Commands", "How the bot's commands work.",
                   "Use !help for the command list.")
        self.kb = KBStore(self.kb_root)
        (self.kb_root / "INDEX.md").write_text(
            KBStore.build_index(self.kb.list_notes_sync()), encoding="utf-8"
        )
        self.event_manager = EventManager(GlobalContext())
        self.event_manager.add_dispatcher(CommandDispatcher())
        await self.event_manager.add_cog(SamplePublicCog)
        await self.event_manager.add_cog(SampleModCog)
        self.help_store = BotHelpStore(self.event_manager)
        self.transcript = Transcript(None, "ask")

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_system_prompt_includes_bot_commands_index_and_tools(self) -> None:
        client = ScriptedClient([text("ok")])
        orch = Orchestrator(client, "small", self.kb, help_store=self.help_store)
        __ = await orch.ask(CTX, "hi", self.transcript, history=[])
        system = client.requests[0]["messages"][0]["content"]
        self.assertIn("Channelbot custom commands index (NOT Ravenfall in-game commands):", system)
        self.assertIn("Ravenfall in-game commands", system)
        self.assertIn("`alpha`", system)
        self.assertIn("[has guide]", system)
        self.assertIn("bot_help_read", client.requests[0]["tools"])
        self.assertIn("bot_help_search", client.requests[0]["tools"])

    async def test_bot_help_tool_descriptions_exclude_in_game_commands(self) -> None:
        client = ScriptedClient([text("ok")])
        orch = Orchestrator(client, "small", self.kb, help_store=self.help_store)
        tools = {t.name: t for t in orch.tools(CTX, "hi", self.transcript, result=mock.MagicMock())}
        self.assertIn("NOT Ravenfall in-game", tools["bot_help_read"].description)
        self.assertIn("NOT Ravenfall in-game", tools["bot_help_search"].description)

    async def test_no_help_store_omits_index_and_tools(self) -> None:
        client = ScriptedClient([text("ok")])
        orch = Orchestrator(client, "small", self.kb)
        __ = await orch.ask(CTX, "hi", self.transcript, history=[])
        self.assertNotIn("Channelbot custom commands index", client.requests[0]["messages"][0]["content"])
        self.assertNotIn("bot_help_read", client.requests[0]["tools"])

    async def test_bot_help_read_answers_command_question_without_research(self) -> None:
        client = ScriptedClient([
            calls(("bot_help_read", {"commands": ["!alpha"]})),
            text("Use !alpha <target> to inspect a target."),
        ])
        orch = Orchestrator(client, "small", self.kb, help_store=self.help_store)
        result = await orch.ask(CTX, "what does the !alpha command do?", self.transcript, history=[])
        self.assertEqual(result.reply, "Use !alpha <target> to inspect a target.")
        self.assertIsNone(result.research)
        lookup = client.tool_results(1)[0]["commands"]["alpha"]
        self.assertEqual(lookup["category"], "SamplePublic")
        self.assertIn("Run the alpha action against a target.", lookup["help"])


class AiHelpCogHelpDocTests(unittest.IsolatedAsyncioTestCase):
    async def test_help_doc_reflects_configured_rate_limits(self) -> None:
        from types import SimpleNamespace
        from bot.cogs.ai_help import AiHelpCog
        from bot.config import Settings

        custom = Settings(
            ai_help_user_rate_limit=6,
            ai_help_user_rate_window_seconds=120,
            ai_help_channel_rate_limit=12,
            ai_help_channel_rate_window_seconds=60,
            ai_help_deep_user_cooldown_seconds=90,
            ai_help_deep_hourly_limit=20,
            ai_help_deep_daily_limit=100,
        )
        fake_service = SimpleNamespace(settings=custom, start=mock.AsyncMock(), stop=mock.AsyncMock())
        event_manager = EventManager(GlobalContext())
        event_manager.add_dispatcher(CommandDispatcher())
        await event_manager.add_cog(AiHelpCog, service=fake_service)

        doc = event_manager.cogs["AiHelpCog"].help_doc
        self.assertIn("6/2 min per user", doc)
        self.assertIn("12/min per channel", doc)
        self.assertIn("90s per-user cooldown", doc)
        self.assertIn("20/hr, 100/day", doc)

        store = BotHelpStore(event_manager)
        cat = store.read(category="AI Help")
        self.assertIn("6/2 min per user", cat["guide"])


if __name__ == "__main__":
    unittest.main()
