"""Run with: python -m unittest tests.test_ai_help_kb

The AI help knowledge base: frontmatter round trips, INDEX.md, locked notes,
serialized concurrent writes and the automatic git commits, in temp git repos.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from bot.ai_help.kb import KBError, KBStore, dump_note, parse_note
from tests.ai_help_fakes import git
from tests.async_case import AsyncTestCase


class FrontmatterTests(unittest.TestCase):
    def test_round_trip_keeps_values_and_order(self):
        meta = {
            "title": 'Dungeons: "loot" & drops',
            "summary": "How loot works: rolls, pity",
            "updated_at": "2026-12-01T23:55:00Z",
            "sources": ["ravennest:src/A.cs", "ravenfall_legacy:Assets/B.cs"],
            "stale": False,
            "stale_reason": None,
            "locked": False,
            "custom": 3,
        }
        text = dump_note(meta, "# Body\n\n- one\n")
        self.assertTrue(text.startswith("---\ntitle: "))
        note = parse_note("game/x.md", text)
        self.assertEqual(note.meta, meta)
        self.assertEqual(note.body, "# Body\n\n- one\n")
        keys = [line.split(":")[0] for line in text.split("---")[1].strip().splitlines() if not line.startswith("  ")]
        self.assertEqual(keys[:3], ["title", "summary", "updated_at"])
        self.assertEqual(keys[-1], "custom")

    def test_note_without_frontmatter(self):
        note = parse_note("stream/rules.md", "just text\r\n")
        self.assertEqual(note.meta, {})
        self.assertEqual(note.body, "just text\n")

    def test_bad_yaml_is_treated_as_empty_meta(self):
        note = parse_note("game/x.md", "---\ntitle: [unclosed\n---\nbody\n")
        self.assertEqual(note.meta, {})


class KBStoreTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "kb"
        self.kb = KBStore(self.root)
        await self.kb.ensure_repo()

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def commits(self) -> list[str]:
        return git(self.root, "log", "--format=%s").splitlines()

    async def write(self, path="game/dungeons.md", **overrides):
        kwargs = dict(
            title="Dungeon Loot",
            summary="How dungeon loot is rolled.",
            body="Loot rolls once per boss.",
            sources=["ravennest:src/DungeonTask.cs"],
            updated_by="researcher",
            commit_message=f"kb: write {path}",
            stamps={"game_version": "v0.9.7", "ravennest_sha": "a1b2c3d", "ravenbot_sha": "e4f5g6h"},
        )
        kwargs.update(overrides)
        return await self.kb.write_note(path, **kwargs)

    async def test_ensure_repo_creates_layout_and_initial_commit(self):
        self.assertTrue((self.root / ".git").is_dir())
        for section in ("stream", "bot", "game"):
            self.assertTrue((self.root / section).is_dir())
        self.assertIn("No notes yet", (self.root / "INDEX.md").read_text(encoding="utf-8"))
        self.assertEqual(self.commits(), ["kb: initialize"])
        await self.kb.ensure_repo()
        self.assertEqual(self.commits(), ["kb: initialize"], "a second ensure_repo must not commit")

    async def test_write_stamps_frontmatter_updates_index_and_commits(self):
        result = await self.write()
        self.assertTrue(result.created)
        self.assertEqual(result.commit_sha, git(self.root, "rev-parse", "HEAD"))
        self.assertEqual(self.commits()[0], "kb: write game/dungeons.md")
        self.assertEqual(git(self.root, "status", "--porcelain"), "")

        note = await self.kb.read_note("game/dungeons.md")
        self.assertEqual(note.meta["title"], "Dungeon Loot")
        self.assertEqual(note.meta["updated_by"], "researcher")
        self.assertEqual(note.meta["game_version"], "v0.9.7")
        self.assertEqual(note.meta["ravennest_sha"], "a1b2c3d")
        self.assertEqual(note.sources, ["ravennest:src/DungeonTask.cs"])
        self.assertIs(note.meta["stale"], False)
        self.assertIsNone(note.meta["stale_reason"])
        self.assertRegex(note.meta["updated_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

        index = (self.root / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("## game", index)
        self.assertIn("- `game/dungeons.md` **Dungeon Loot**: How dungeon loot is rolled.", index)

    async def test_rewrite_clears_stale_flag(self):
        await self.write()
        flagged, sha = await self.kb.mark_stale([("game/dungeons.md", "source changed")], "kb(stale): flag {n} notes")
        self.assertEqual(flagged, ["game/dungeons.md"])
        self.assertEqual(self.commits()[0], "kb(stale): flag 1 notes")
        self.assertIn("[STALE]", await self.kb.index_text())
        note = await self.kb.read_note("game/dungeons.md")
        self.assertTrue(note.stale)
        self.assertEqual(note.meta["stale_reason"], "source changed")

        result = await self.write(body="New body")
        self.assertFalse(result.created)
        note = await self.kb.read_note("game/dungeons.md")
        self.assertFalse(note.stale)
        self.assertNotIn("[STALE]", await self.kb.index_text())

    async def edit(self, path="game/dungeons.md", **overrides):
        kwargs = dict(
            edits=[{"old_text": "once", "new_text": "twice"}],
            add_sources=["ravenfall_legacy:Assets/Loot.cs"],
            updated_by="researcher",
            commit_message=f"kb: edit {path}",
            stamps={"game_version": "v0.9.8"},
        )
        kwargs.update(overrides)
        return await self.kb.edit_note(path, **kwargs)

    async def test_edit_replaces_text_keeps_metadata_and_merges_sources(self):
        await self.write(body="Loot rolls once per boss.\n\nPity after 10 runs.\n")
        await self.kb.mark_stale([("game/dungeons.md", "source changed")], "kb(stale): flag {n}")
        result = await self.edit(add_sources=["ravennest:src/DungeonTask.cs", "ravenfall_legacy:Assets/Loot.cs"])
        self.assertFalse(result.created)
        self.assertEqual(self.commits()[0], "kb: edit game/dungeons.md")
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        note = await self.kb.read_note("game/dungeons.md")
        self.assertEqual(note.body, "Loot rolls twice per boss.\n\nPity after 10 runs.\n")
        self.assertEqual(note.meta["title"], "Dungeon Loot")
        self.assertEqual(note.meta["summary"], "How dungeon loot is rolled.")
        self.assertEqual(note.meta["game_version"], "v0.9.8")
        self.assertEqual(note.meta["ravennest_sha"], "a1b2c3d", "stamps not passed are kept")
        self.assertEqual(note.sources, ["ravennest:src/DungeonTask.cs", "ravenfall_legacy:Assets/Loot.cs"])
        self.assertFalse(note.stale)

    async def test_edit_can_change_title_and_summary_and_applies_edits_in_order(self):
        await self.write(body="a b a\n")
        await self.edit(
            edits=[{"old_text": "a", "new_text": "c", "replace_all": True}, {"old_text": "c b", "new_text": "d"}],
            title="Dungeon Drops", summary="Drops.",
        )
        note = await self.kb.read_note("game/dungeons.md")
        self.assertEqual(note.body, "d c\n")
        self.assertEqual(note.meta["title"], "Dungeon Drops")
        self.assertEqual(note.meta["summary"], "Drops.")
        self.assertIn("**Dungeon Drops**: Drops.", await self.kb.index_text())

    async def test_failed_edit_changes_nothing(self):
        await self.write(body="one one two\n")
        before = (self.root / "game" / "dungeons.md").read_text(encoding="utf-8")
        head = git(self.root, "rev-parse", "HEAD")
        bad = [
            [{"old_text": "two", "new_text": "2"}, {"old_text": "missing", "new_text": "x"}],
            [{"old_text": "one", "new_text": "1"}],
            [{"old_text": "", "new_text": "x"}],
            [{"old_text": "two"}],
            [],
        ]
        for edits in bad:
            with self.subTest(edits=edits), self.assertRaises(KBError):
                await self.edit(edits=edits)
        with self.assertRaises(KBError):
            await self.edit(path="game/missing.md")
        self.assertEqual((self.root / "game" / "dungeons.md").read_text(encoding="utf-8"), before)
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), head)

    async def test_edit_refuses_locked_notes(self):
        (self.root / "stream").mkdir(exist_ok=True)
        (self.root / "stream" / "rules.md").write_text(
            dump_note({"title": "Rules", "summary": "Be nice", "locked": True}, "Be nice."), encoding="utf-8",
        )
        with self.assertRaises(KBError):
            await self.edit(path="stream/rules.md", edits=[{"old_text": "nice", "new_text": "mean"}])

    async def test_locked_notes_cannot_be_written_deleted_or_flagged(self):
        (self.root / "stream").mkdir(exist_ok=True)
        (self.root / "stream" / "rules.md").write_text(
            dump_note({"title": "Rules", "summary": "Be nice", "locked": True}, "Be nice."), encoding="utf-8",
        )
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "human rules")
        with self.assertRaises(KBError):
            await self.write("stream/rules.md")
        with self.assertRaises(KBError):
            await self.kb.delete_note("stream/rules.md", "spam")
        flagged, sha = await self.kb.mark_stale([("stream/rules.md", "x")], "kb(stale): flag {n}")
        self.assertEqual(flagged, [])
        self.assertIsNone(sha)
        self.assertIn("Be nice.", (self.root / "stream" / "rules.md").read_text(encoding="utf-8"))

    async def test_bad_paths_are_refused(self):
        for path in ("../outside.md", "INDEX.md", "game/Upper.md", "other/x.md", "game/x.txt", "/etc/passwd", "game/../../x.md"):
            with self.subTest(path=path):
                with self.assertRaises(KBError):
                    await self.write(path)
        with self.assertRaises(KBError):
            await self.kb.read_note("../../secret.md")
        self.assertFalse((Path(self.tmp.name) / "outside.md").exists())

    async def test_oversized_notes_are_refused(self):
        with self.assertRaises(KBError):
            await self.write(body="x" * 40_000)
        self.assertIsNone(await self.kb.read_note("game/dungeons.md"))

    async def test_concurrent_writes_are_serialized_into_separate_commits(self):
        paths = [f"game/topic-{i}.md" for i in range(8)]
        results = await asyncio.gather(*(self.write(p, title=f"Topic {i}") for i, p in enumerate(paths)))
        self.assertEqual(len({r.commit_sha for r in results}), 8)
        self.assertEqual(int(git(self.root, "rev-list", "--count", "HEAD")), 9)
        index = await self.kb.index_text()
        for p in paths:
            self.assertIn(p, index)
        self.assertEqual(git(self.root, "status", "--porcelain"), "")

    async def test_delete_commits_and_updates_index(self):
        await self.write()
        sha = await self.kb.delete_note("game/dungeons.md", "merged into another note")
        self.assertEqual(sha, git(self.root, "rev-parse", "HEAD"))
        self.assertTrue(self.commits()[0].startswith("kb: delete game/dungeons.md"))
        self.assertNotIn("dungeons", await self.kb.index_text())
        with self.assertRaises(KBError):
            await self.kb.delete_note("game/dungeons.md", "again")

    async def test_search_ranks_title_hits_first(self):
        await self.write("game/sailing.md", title="Sailing Exp", summary="Sailing exp formula", body="exp exp")
        await self.write("game/fishing.md", title="Fishing", summary="Fish", body="mentions sailing once")
        hits = await self.kb.search("sailing exp")
        self.assertEqual([h.path for h in hits][:2], ["game/sailing.md", "game/fishing.md"])
        self.assertEqual(await self.kb.search("?"), [])

    async def test_read_notes_for_tool_reports_missing_and_caps_count(self):
        await self.write()
        out = await self.kb.read_notes_for_tool(["game/dungeons.md", "game/missing.md", "../x.md", "game/4.md"])
        self.assertEqual(out["game/dungeons.md"]["title"], "Dungeon Loot")
        self.assertEqual(out["game/missing.md"], {"error": "No such note"})
        self.assertIn("error", out["../x.md"])
        self.assertNotIn("game/4.md", out)

    async def test_read_note_lines_numbers_and_pages_the_body(self):
        from bot.ai_help import kb as kb_module

        await self.write(body="Loot rolls once per boss.\n\nPity after 10 runs.")
        out = await self.kb.read_note_lines_for_tool("game/dungeons.md")
        self.assertEqual(out["title"], "Dungeon Loot")
        self.assertEqual(out["summary"], "How dungeon loot is rolled.")
        self.assertEqual(out["total_lines"], 3)
        self.assertEqual(out["body"], "1: Loot rolls once per boss.\n2: \n3: Pity after 10 runs.")
        self.assertNotIn("truncated", out)
        page = await self.kb.read_note_lines_for_tool("game/dungeons.md", start_line=3)
        self.assertEqual((page["showing_lines"], page["body"]), ("3-3", "3: Pity after 10 runs."))
        self.assertEqual(await self.kb.read_note_lines_for_tool("game/missing.md"), {"error": "No such note"})

        long_body = "\n".join(f"line {i} " + "x" * 60 for i in range(1, 401))
        await self.write(body=long_body)
        first = await self.kb.read_note_lines_for_tool("game/dungeons.md")
        self.assertTrue(first["truncated"])
        self.assertLessEqual(len(first["body"]), kb_module.MAX_READ_CHARS)
        rest = await self.kb.read_note_lines_for_tool("game/dungeons.md", start_line=first["next_start_line"])
        self.assertTrue(rest["body"].startswith(f"{first['next_start_line']}: line {first['next_start_line']} "))
        self.assertNotIn("truncated", rest)

    async def test_edit_rejects_old_text_copied_with_line_numbers(self):
        from bot.ai_help.kb import KBError

        await self.write()
        with self.assertRaisesRegex(KBError, "leave out the line numbers"):
            __ = await self.edit(edits=[{"old_text": "1: Loot rolls once", "new_text": "Loot rolls twice"}])

    async def test_append_feedback_writes_and_commits_outside_index(self):
        from bot.ai_help.kb import FEEDBACK_NAME, KBError, make_feedback_tool
        from bot.ai_help.client import ToolError

        sha = await self.kb.append_feedback(
            "orchestrator",
            "missing_info",
            "No stream/schedule.md note exists yet.",
            channel="town1",
            caller="alice",
            session_id="s1",
        )
        self.assertIsNotNone(sha)
        content = (self.kb.root / FEEDBACK_NAME).read_text(encoding="utf-8")
        self.assertIn("[missing_info] (orchestrator)", content)
        self.assertIn("channel=`town1`, caller=`alice`, session=`s1`", content)
        self.assertIn("No stream/schedule.md note exists yet.", content)

        # Excluded from INDEX.md, list_notes, search, and delete_note
        self.assertNotIn(FEEDBACK_NAME, await self.kb.index_text())
        self.assertEqual(await self.kb.list_notes(), [])
        self.assertEqual(await self.kb.search("schedule"), [])
        with self.assertRaises(KBError):
            __ = await self.kb.delete_note(FEEDBACK_NAME, "nope")
        with self.assertRaises(KBError):
            __ = await self.kb.append_feedback("orchestrator", "invalid_cat", "hi")

        # Tool enforces per-session cap
        tool = make_feedback_tool(self.kb, agent="researcher", channel="town1", caller="bob", max_entries=2)
        res1 = await tool.handler(category="bug", message="first")
        res2 = await tool.handler(category="suggestion", message="second")
        self.assertTrue(res1["recorded"])
        self.assertTrue(res2["recorded"])
        with self.assertRaises(ToolError):
            __ = await tool.handler(category="bug", message="third")


if __name__ == "__main__":
    unittest.main()
