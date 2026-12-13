"""Run with: python -m unittest tests.test_ai_help_invalidation

Source repo syncing (clone, fast-forward, release tags) and the hybrid
invalidation pass that flags KB notes after upstream changes, using temp git
repos and a scripted stand-in for OpenCode Go.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from bot.ai_help.invalidator import INVALIDATOR_CACHE_KEY, Invalidator
from bot.ai_help.kb import KBStore, dump_note
from bot.ai_help.service import AiHelpService
from bot.ai_help.sync import SourceRepoConfig, SourceSyncer, SyncResult
from bot.commands.global_context import GlobalContext
from bot.config import Settings
from tests.ai_help_fakes import ScriptedClient, calls, commit, git, make_repo, text
from tests.async_case import AsyncTestCase


def note_file(root: Path, path: str, title: str, sources: list[str], **meta) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        dump_note({"title": title, "summary": f"About {title}.", "sources": sources, "stale": False, **meta}, "Body.\n"),
        encoding="utf-8",
    )


class SyncTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_branch_mode_clones_then_fast_forwards(self):
        upstream = self.base / "up"
        first = make_repo(upstream, {"src/Loot.cs": "int Rolls = 3;", "README.md": "x"})
        syncer = SourceSyncer([SourceRepoConfig("ravennest", str(self.base / "clone"), str(upstream), "branch")])
        result = await syncer.sync("ravennest")
        self.assertIsNone(result.error)
        self.assertTrue(result.cloned)
        self.assertFalse(result.changed, "a fresh clone has nothing to invalidate")
        self.assertEqual(result.new_sha, first)

        second = commit(upstream, {"src/Loot.cs": "int Rolls = 4;", "src/New.cs": "//"}, "more loot")
        result = await syncer.sync("ravennest")
        self.assertTrue(result.changed)
        self.assertEqual((result.old_sha, result.new_sha, result.new_ref), (first, second, "main"))
        self.assertEqual(result.describe(), f"ravennest: {first[:7]}..{second[:7]}")
        self.assertEqual(sorted(syncer.changed_files("ravennest", first, second)), ["src/Loot.cs", "src/New.cs"])
        self.assertIn("more loot", syncer.log_stat("ravennest", first, second))

        again = await syncer.sync("ravennest")
        self.assertFalse(again.changed)
        self.assertIn("up to date", again.describe())
        self.assertEqual(syncer.due(), [])
        stamps = await syncer.stamps()
        self.assertEqual(stamps["ravennest_sha"], second[:7])
        self.assertIsNone(stamps["game_version"])

    async def test_release_mode_follows_latest_release_then_newest_tag(self):
        upstream = self.base / "legacy"
        make_repo(upstream, {"Game.cs": "v1"}, date="2026-01-01T00:00:00")
        git(upstream, "tag", "v1.0")
        commit(upstream, {"Game.cs": "v2"}, "v2", date="2026-02-01T00:00:00")
        git(upstream, "tag", "v2.0")
        commit(upstream, {"Game.cs": "unreleased"}, "wip", date="2026-03-01T00:00:00")

        releases = {"tag": "v1.0"}

        async def latest_release(_url):
            return releases["tag"]

        clone = self.base / "clone"
        syncer = SourceSyncer(
            [SourceRepoConfig("ravenfall_legacy", str(clone), str(upstream), "release_tag")],
            latest_release=latest_release,
        )
        result = await syncer.sync("ravenfall_legacy")
        self.assertIsNone(result.error)
        self.assertEqual(result.new_ref, "v1.0")
        self.assertEqual((clone / "Game.cs").read_text(encoding="utf-8"), "v1")

        releases["tag"] = None
        result = await syncer.sync("ravenfall_legacy")
        self.assertTrue(result.changed)
        self.assertEqual(result.describe(), "ravenfall_legacy: v1.0 -> v2.0")
        self.assertEqual((clone / "Game.cs").read_text(encoding="utf-8"), "v2", "the newest tag, not the branch tip")
        self.assertEqual((await syncer.stamps())["game_version"], "v2.0")

    async def test_release_date_mode_pins_to_the_followed_release(self):
        legacy_up = self.base / "legacy"
        make_repo(legacy_up, {"Game.cs": "v1"}, date="2026-01-10T00:00:00+00:00")
        git(legacy_up, "tag", "v1.0")
        commit(legacy_up, {"Game.cs": "v2"}, "v2", date="2026-02-10T00:00:00+00:00")
        git(legacy_up, "tag", "v2.0")

        bot_up = self.base / "bot"
        __ = make_repo(bot_up, {"Commands.cs": "jan"}, date="2026-01-05T00:00:00+00:00")
        # After v1.0's tag commit, but before GitHub published the release.
        jan_late = commit(bot_up, {"Commands.cs": "jan late"}, "jan late", date="2026-01-11T00:00:00+00:00")
        feb = commit(bot_up, {"Commands.cs": "feb"}, "feb", date="2026-02-05T00:00:00+00:00")
        __ = commit(bot_up, {"Commands.cs": "unreleased"}, "wip", date="2026-03-01T00:00:00+00:00")

        releases = {"tag": "v1.0"}
        published = {"v1.0": "2026-01-12T00:00:00Z"}
        lookups: list[str] = []

        async def latest_release(_url):
            return releases["tag"]

        async def release_published(_url, tag):
            lookups.append(tag)
            return published.get(tag)

        clone = self.base / "bot_clone"
        syncer = SourceSyncer(
            [
                SourceRepoConfig("ravenfall_legacy", str(self.base / "legacy_clone"), str(legacy_up), "release_tag"),
                SourceRepoConfig("ravenbot", str(clone), str(bot_up), "release_date", follows="ravenfall_legacy"),
            ],
            latest_release=latest_release,
            release_published=release_published,
        )
        result = await syncer.sync("ravenbot")
        self.assertIn("not on a release tag", result.error)

        __ = await syncer.sync("ravenfall_legacy")
        result = await syncer.sync("ravenbot")
        self.assertIsNone(result.error)
        self.assertEqual(result.new_sha, jan_late, "pinned to the publish time, not the tag's commit date")
        self.assertEqual((clone / "Commands.cs").read_text(encoding="utf-8"), "jan late")

        again = await syncer.sync("ravenbot")
        self.assertFalse(again.changed)
        self.assertEqual(lookups, ["v1.0"], "the publish time is looked up once per release")
        self.assertEqual(syncer.due(), [])

        # A new release with no GitHub publish time falls back to the tag's commit date,
        # and makes ravenbot due straight away.
        releases["tag"] = "v2.0"
        result = await syncer.sync("ravenfall_legacy")
        self.assertTrue(result.changed)
        self.assertEqual(syncer.due(), ["ravenbot"])
        result = await syncer.sync("ravenbot")
        self.assertTrue(result.changed)
        self.assertEqual((result.old_sha, result.new_sha), (jan_late, feb))
        self.assertEqual((await syncer.stamps())["ravenbot_sha"], feb[:7])

    async def test_errors_are_returned_not_raised(self):
        (self.base / "busy").mkdir()
        (self.base / "busy" / "file.txt").write_text("x", encoding="utf-8")
        syncer = SourceSyncer([SourceRepoConfig("ravenbot", str(self.base / "busy"), "unused", "branch")])
        result = await syncer.sync("ravenbot")
        self.assertIn("not a git clone", result.error)
        self.assertIn("failed", result.describe())
        self.assertEqual((await syncer.sync("nope")).error, "not configured")


class InvalidationTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.upstream = self.base / "up"
        self.first = make_repo(self.upstream, {"src/Loot.cs": "3", "src/Sailing.cs": "25", "src/Other.cs": "x"})
        self.syncer = SourceSyncer([SourceRepoConfig("ravennest", str(self.base / "clone"), str(self.upstream), "branch")])
        _ = await self.syncer.sync("ravennest")

        self.kb = KBStore(self.base / "kb")
        await self.kb.ensure_repo()
        root = self.base / "kb"
        note_file(root, "game/loot.md", "Loot", ["ravennest:src/Loot.cs"])
        note_file(root, "game/sailing.md", "Sailing", ["ravennest:src/Sailing.cs"], locked=True)
        note_file(root, "game/raids.md", "Raids", ["ravennest:src/Raid.cs"])
        note_file(root, "game/legacy.md", "Legacy loot", ["ravenfall_legacy:src/Loot.cs"])
        note_file(root, "stream/rules.md", "Rules", [])
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "seed notes")
        self.second = commit(self.upstream, {"src/Loot.cs": "4", "src/Sailing.cs": "30"}, "rebalance loot and sailing")
        self.result = await self.syncer.sync("ravennest")
        self.assertTrue(self.result.changed)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_deterministic_and_agent_flags_commit_once(self):
        client = ScriptedClient([
            calls(("mark_notes_stale", {"updates": [
                {"path": "game/raids.md", "reason": "Loot rebalance affects raid rewards"},
                {"path": "game/loot.md", "reason": "dup"},
                {"path": "game/sailing.md", "reason": "locked"},
                {"path": "game/made-up.md", "reason": "unknown"},
            ]})),
            text("Flagged raids."),
        ])
        logs = self.base / "logs"
        invalidator = Invalidator(self.kb, self.syncer, client, "small", transcripts_dir=str(logs))
        result = await invalidator.run(self.result)
        self.assertIsNone(result.error)
        self.assertEqual(result.deterministic, ["game/loot.md"], "locked and other-repo notes are skipped")
        self.assertEqual(result.agent, ["game/raids.md"])
        self.assertEqual(sorted(result.flagged), ["game/loot.md", "game/raids.md"])
        self.assertEqual(client.tool_results(1)[0]["rejected_unknown_or_already_flagged"],
                         ["game/loot.md", "game/sailing.md", "game/made-up.md"])
        self.assertEqual([r["session_id"] for r in client.requests], [INVALIDATOR_CACHE_KEY] * 2)
        prompt = client.requests[0]["messages"][1]["content"]
        self.assertIn("rebalance loot and sailing", prompt)
        self.assertIn("src/Loot.cs", prompt)

        rng = f"{self.first[:7]}..{self.second[:7]}"
        loot = await self.kb.read_note("game/loot.md")
        self.assertTrue(loot.stale)
        self.assertEqual(loot.meta["stale_reason"], f"Cited source file(s) changed in ravennest ({rng})")
        raids = await self.kb.read_note("game/raids.md")
        self.assertEqual(raids.meta["stale_reason"], f"Loot rebalance affects raid rewards (ravennest {rng})")
        self.assertFalse((await self.kb.read_note("game/sailing.md")).stale)
        self.assertIn("[STALE]", await self.kb.index_text())
        self.assertEqual(git(self.kb.root, "log", "-1", "--format=%s"), f"kb(stale): flag 2 notes after ravennest {rng}")
        self.assertEqual(git(self.kb.root, "rev-parse", "HEAD"), result.commit_sha)
        self.assertEqual(len(list(logs.rglob("*_invalidation_*.jsonl"))), 1)

    async def test_deterministic_only_without_a_model(self):
        before = git(self.kb.root, "rev-parse", "HEAD")
        result = await Invalidator(self.kb, self.syncer).run(self.result)
        self.assertEqual(result.flagged, ["game/loot.md"])
        self.assertNotEqual(result.commit_sha, before)
        again = await Invalidator(self.kb, self.syncer).run(self.result)
        self.assertEqual(again.flagged, [], "already-stale notes aren't flagged twice")
        self.assertIsNone(again.commit_sha)

    async def test_unchanged_result_does_nothing(self):
        result = await Invalidator(self.kb, self.syncer).run(SyncResult("ravennest", self.second, self.second))
        self.assertEqual((result.flagged, result.commit_sha), ([], None))

    async def test_failed_agent_pass_keeps_deterministic_flags(self):
        from bot.ai_help.client import QuotaExceededError
        client = ScriptedClient([QuotaExceededError("429")])
        result = await Invalidator(self.kb, self.syncer, client, "small").run(self.result)
        self.assertIsNone(result.error)
        self.assertEqual(result.flagged, ["game/loot.md"])


class ServiceSyncTests(AsyncTestCase):
    async def test_force_sync_from_another_loop_flags_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            upstream = base / "up"
            first = make_repo(upstream, {"src/Loot.cs": "3"})
            syncer = SourceSyncer([SourceRepoConfig("ravennest", str(base / "clone"), str(upstream), "branch")])
            settings = Settings(
                ai_help_enabled=True, opencode_api_key="k", ai_help_orchestrator_model="small",
                ai_help_kb_dir=str(base / "kb"), ai_help_transcripts_dir=str(base / "logs"),
                ai_help_chat_log_enabled=False,
            )
            service = AiHelpService(settings, GlobalContext(), channelbot_root=base,
                                    client=ScriptedClient([]), syncer=syncer)
            service.loop = asyncio.get_running_loop()
            service._sync_lock = asyncio.Lock()
            await service.kb.ensure_repo()

            out = await service.sync_and_invalidate()
            self.assertTrue(out[0][0].cloned)
            self.assertIsNone(out[0][1])

            note_file(base / "kb", "game/loot.md", "Loot", ["ravennest:src/Loot.cs"])
            git(base / "kb", "add", "-A")
            git(base / "kb", "commit", "-q", "-m", "seed")
            second = commit(upstream, {"src/Loot.cs": "4"}, "loot")

            out = await asyncio.to_thread(lambda: asyncio.run(service.force_sync("ravennest")))
            result, inval = out[0]
            self.assertEqual((result.old_sha, result.new_sha), (first, second))
            self.assertEqual(inval.flagged, ["game/loot.md"])
            self.assertEqual(service.last_sync_report, [f"ravennest: {first[:7]}..{second[:7]}"])
            status = await service.status()
            self.assertIsNotNone(status)

    async def test_game_updater_triggers_legacy_and_ravenbot_sync(self):
        from types import SimpleNamespace
        from bot.ravenfallupdater import RFGameUpdater

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            legacy_up = base / "legacy_up"
            bot_up = base / "bot_up"
            nest_up = base / "nest_up"
            __ = make_repo(legacy_up, {"Game.cs": "v1"})
            git(legacy_up, "tag", "v1.0.0")
            __ = make_repo(bot_up, {"Commands.cs": "v1"})
            __ = make_repo(nest_up, {"Server.cs": "v1"})

            syncer = SourceSyncer([
                SourceRepoConfig("ravenfall_legacy", str(base / "legacy"), str(legacy_up), "release", interval_minutes=9999),
                SourceRepoConfig("ravenbot", str(base / "bot"), str(bot_up), "branch", interval_minutes=9999),
                SourceRepoConfig("ravennest", str(base / "nest"), str(nest_up), "branch", interval_minutes=9999),
            ])
            updater = RFGameUpdater(SimpleNamespace(channels=[]))
            ctx = GlobalContext(ravenfall_manager=SimpleNamespace(game_updater=updater, channels=[]))
            settings = Settings(
                ai_help_enabled=True, opencode_api_key="k", ai_help_orchestrator_model="small",
                ai_help_kb_dir=str(base / "kb"), ai_help_transcripts_dir=str(base / "logs"),
                ai_help_chat_log_enabled=False,
            )
            service = AiHelpService(settings, ctx, channelbot_root=base,
                                    client=ScriptedClient([]), syncer=syncer)
            synced: list[list[str] | None] = []
            done = asyncio.Event()

            async def fake_sync(names=None):
                synced.append(names)
                done.set()
                return []

            service.sync_and_invalidate = fake_sync
            await service.start()
            try:
                await updater._notify_updated("0.9.7.0")
                await asyncio.wait_for(done.wait(), timeout=5)
                self.assertEqual(synced, [["ravenfall_legacy", "ravenbot"]])
            finally:
                await service.stop()

            self.assertEqual(updater._on_updated, [])

    async def test_game_updater_hooked_when_manager_comes_after_start(self):
        # main.py starts the cogs before it makes the RFChannelManager
        from types import SimpleNamespace
        from bot.ravenfallupdater import RFGameUpdater

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            syncer = SourceSyncer([
                SourceRepoConfig("ravenfall_legacy", str(base / "legacy"), "", "release_tag", interval_minutes=9999),
                SourceRepoConfig("ravenbot", str(base / "bot"), "", "release_date", interval_minutes=9999,
                                 follows="ravenfall_legacy"),
            ])
            ctx = GlobalContext()
            settings = Settings(
                ai_help_enabled=True, opencode_api_key="k", ai_help_orchestrator_model="small",
                ai_help_kb_dir=str(base / "kb"), ai_help_transcripts_dir=str(base / "logs"),
                ai_help_chat_log_enabled=False,
            )
            service = AiHelpService(settings, ctx, channelbot_root=base,
                                    client=ScriptedClient([]), syncer=syncer)
            synced: list[list[str] | None] = []
            done = asyncio.Event()

            async def fake_sync(names=None):
                synced.append(names)
                if names == ["ravenfall_legacy", "ravenbot"]:
                    done.set()
                return []

            service.sync_and_invalidate = fake_sync
            await service.start()
            try:
                updater = RFGameUpdater(SimpleNamespace(channels=[]))
                ctx.ravenfall_manager = SimpleNamespace(game_updater=updater, channels=[])
                service._attach_updater()
                service._attach_updater()
                self.assertEqual(len(updater._on_updated), 1)
                await updater._notify_updated("0.9.8.4a")
                await asyncio.wait_for(done.wait(), timeout=5)
            finally:
                await service.stop()

            self.assertEqual(updater._on_updated, [])


if __name__ == "__main__":
    unittest.main()
