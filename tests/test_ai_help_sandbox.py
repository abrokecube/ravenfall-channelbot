"""Run with: python -m unittest tests.test_ai_help_sandbox

The Code Researcher's read-only source sandbox (path traversal, symlink escapes,
size caps, the channelbot_docs allowlist), the compute script language, and its worker pool.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import threading
import tempfile
import textwrap
import time
import time as _time
import unittest
from pathlib import Path
from unittest.mock import patch

from bot.ai_help.client import TOOL_RESULTS
from bot.ai_help.scripting import lang
from bot.ai_help.scripting.pool import ComputeError, ComputePool, game_data
from bot.ai_help import grep_worker
from bot.ai_help.sandbox import (
    MAX_OUTPUT_CHARS,
    MAX_READ_CHARS,
    MAX_READ_LINES,
    MathError,
    SandboxError,
    SourceSandbox,
    SourceSession,
    make_compute_tool,
    safe_eval,
    trim_wildcards,
)
from tests.ai_help_fakes import commit, git, make_repo
from tests.async_case import AsyncTestCase


def write(root: Path, rel: str, content: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.nest = base / "RavenNest"
        self.bot = base / "channelbot"
        self.outside = base / "secret.txt"
        self.outside.write_text("top secret", encoding="utf-8")
        write(self.nest, "src/Game/DungeonTask.cs", "class DungeonTask {\n  int LootRolls = 3;\n}\n")
        write(self.nest, "src/Game/Sailing.cs", "// sailing exp\nvar exp = (level * 2);\n")
        write(self.nest, "big.txt", "\n".join(f"line {i}" for i in range(1, 1001)))
        write(self.nest, ".git/config", "[core]")
        write(self.bot, "docs/architecture.md", "# Arch\ncredits are earned idly\n")
        write(self.bot, "bot/cogs/redeem_rf.py", "CREDITS = 5\n")
        write(self.bot, "bot/config.py", "API_KEY = 'x'\n")
        write(self.bot, ".env", "TWITCH_APP_SECRET=hunter2\n")
        write(self.bot, "channels.json", "[]")
        write(self.bot, "data/item_values.json", "{}")
        write(self.bot, "data/definitions.yaml", "a: b")
        write(self.bot, "data/other.json", "{}")
        self.sandbox = SourceSandbox.from_paths(ravennest=self.nest, channelbot=self.bot, ravenbot=base / "missing")

    def tearDown(self):
        self.tmp.cleanup()

    def test_available_skips_missing_repos(self):
        self.assertEqual(sorted(self.sandbox.available()), ["channelbot_docs", "ravennest"])
        with self.assertRaises(SandboxError):
            self.sandbox.read("ravenbot", "x.cs")
        with self.assertRaises(SandboxError):
            self.sandbox.read("nope", "x.cs")

    def test_path_traversal_and_absolute_paths_are_refused(self):
        for path in ("../secret.txt", "src/../../secret.txt", str(self.outside), "/etc/passwd", "C:/Windows/win.ini", "~/x"):
            with self.subTest(path=path):
                with self.assertRaises(SandboxError):
                    self.sandbox.read("ravennest", path)

    def test_symlink_escape_is_refused(self):
        link = self.nest / "src" / "escape.txt"
        dir_link = self.nest / "src" / "outdir"
        try:
            os.symlink(self.outside, link)
            os.symlink(self.outside.parent, dir_link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need extra privileges here")
        with self.assertRaises(SandboxError):
            self.sandbox.read("ravennest", "src/escape.txt")
        with self.assertRaises(SandboxError):
            self.sandbox.read("ravennest", "src/outdir/secret.txt")
        self.assertNotIn("src/escape.txt", self.sandbox.glob("ravennest", "**/*.txt"))
        grep = self.sandbox.grep("ravennest", "top secret")
        self.assertEqual(grep["matches"], [])

    def test_git_folder_is_never_read_or_listed(self):
        with self.assertRaises(SandboxError):
            self.sandbox.read("ravennest", ".git/config")
        self.assertFalse(any(p.startswith(".git") for p in self.sandbox.glob("ravennest", "**/*")))

    def test_read_is_numbered_and_capped(self):
        text = self.sandbox.read("ravennest", "big.txt", 1, 5000)[1]
        lines = text.splitlines()
        self.assertTrue(lines[0].startswith(f"ravennest:big.txt lines 1-{MAX_READ_LINES} of 1000"))
        self.assertEqual(len(lines), MAX_READ_LINES + 1)
        self.assertEqual(lines[1], "1: line 1")
        middle = self.sandbox.read("ravennest", "big.txt", 500, 502)[1].splitlines()
        self.assertEqual(middle[1:], ["500: line 500", "501: line 501", "502: line 502"])

    def test_read_caps_characters(self):
        write(self.nest, "wide.txt", "\n".join("x" * 500 for _ in range(100)))
        text = self.sandbox.read("ravennest", "wide.txt")[1]
        self.assertLess(len(text), MAX_READ_CHARS + 1_000)
        self.assertIn("output cap reached", text)

    def test_glob_and_grep(self):
        self.assertEqual(self.sandbox.glob("ravennest", "**/*Task*.cs"), ["src/Game/DungeonTask.cs"])
        self.assertEqual(self.sandbox.glob("ravennest", "*.cs"), ["src/Game/DungeonTask.cs", "src/Game/Sailing.cs"])
        result = self.sandbox.grep("ravennest", r"LootRolls\s*=")
        self.assertEqual(result["matches"], [{"path": "src/Game/DungeonTask.cs", "line": 2, "text": "int LootRolls = 3;"}])
        literal = self.sandbox.grep("ravennest", "(level * 2", path_glob="**/*.cs")
        self.assertEqual([m["path"] for m in literal["matches"]], ["src/Game/Sailing.cs"])
        capped = self.sandbox.grep("ravennest", "line", limit=3)
        self.assertEqual(len(capped["matches"]), 3)
        self.assertTrue(capped["truncated"])
        with self.assertRaises(SandboxError):
            self.sandbox.glob("ravennest", "../*")

    def test_grep_wildcards_on_a_long_line_are_fast(self):
        # RavenNest's items.json and encoder.json are one line of up to a million
        # characters. `.*thorn.*` over them held the GIL for minutes and froze the bot.
        write(self.nest, "data/items.json", '{"name":"x","stat":1},' * 40_000 + '{"name":"Thorn Ring"}')
        start = time.monotonic()
        result = self.sandbox.grep("ravennest", "(?i).*thorn.*")
        self.assertLess(time.monotonic() - start, 10)
        [match] = result["matches"]
        self.assertEqual(match["path"], "data/items.json")
        self.assertIn("Thorn Ring", match["text"])
        self.assertLessEqual(len(match["text"]), 241)

    def test_grep_that_runs_too_long_is_stopped(self):
        write(self.nest, "data/slow.txt", "a" * 40 + "!")
        with patch("bot.ai_help.sandbox.GREP_TIMEOUT_SECONDS", 1):
            start = time.monotonic()
            with self.assertRaises(SandboxError) as caught:
                self.sandbox.grep("ravennest", "(a+)+$", path_glob="data/slow.txt")
        self.assertLess(time.monotonic() - start, 10)
        self.assertIn("was stopped", str(caught.exception))

    def test_trim_wildcards(self):
        cases = {
            ".*thorn.*": "thorn",
            "(?i).*thorn.*$": "(?i)thorn",
            "^.*?Enchant": "Enchant",
            "thorn\\.*": "thorn\\.*",
            "thorn\\\\.*": "thorn\\\\",
            ".*a|b.*": ".*a|b.*",
            ".*": ".*",
            "^Thorn": "^Thorn",
        }
        for pattern, expected in cases.items():
            with self.subTest(pattern=pattern):
                self.assertEqual(trim_wildcards(pattern), expected)

    def test_channelbot_docs_allowlist(self):
        self.assertIn("credits", self.sandbox.read("channelbot_docs", "docs/architecture.md")[1])
        self.assertIn("CREDITS", self.sandbox.read("channelbot_docs", "bot/cogs/redeem_rf.py")[1])
        self.sandbox.read("channelbot_docs", "data/item_values.json")
        for path in (".env", "channels.json", "bot/config.py", "data/other.json", "data.db", "logs/x.log"):
            with self.subTest(path=path):
                with self.assertRaises(SandboxError):
                    self.sandbox.read("channelbot_docs", path)
        listed = self.sandbox.glob("channelbot_docs", "**/*")
        self.assertEqual(
            sorted(listed),
            ["bot/cogs/redeem_rf.py", "data/definitions.yaml", "data/item_values.json", "docs/architecture.md"],
        )
        self.assertEqual(self.sandbox.grep("channelbot_docs", "hunter2")["matches"], [])

    def test_session_records_files_read(self):
        session = SourceSession(self.sandbox)
        session.read("ravennest", "src\\Game\\DungeonTask.cs")
        session.grep("ravennest", "exp")
        self.assertEqual(session.read_files, {"ravennest:src/Game/DungeonTask.cs"})

    def test_read_returns_a_whole_section_at_once(self):
        # Researchers re-read a file in 80-line slices when a read stopped at 200 lines
        self.assertGreaterEqual(MAX_READ_LINES, 350)
        self.assertGreaterEqual(MAX_READ_CHARS, 24_000)
        lines = self.sandbox.read("ravennest", "big.txt")[1].splitlines()
        self.assertEqual(lines[0], f"ravennest:big.txt lines 1-{MAX_READ_LINES} of 1000")
        self.assertEqual(lines[-1], f"{MAX_READ_LINES}: line {MAX_READ_LINES}")

    def test_literal_glob_prefix_walks_only_that_folder(self):
        for i in range(20):
            write(self.nest, f"unrelated/deep/f{i}.txt", "LootRolls\n")
        scanned: list[str] = []
        real_scandir = os.scandir

        def recording_scandir(path):
            scanned.append(Path(path).resolve().relative_to(self.nest.resolve()).as_posix())
            return real_scandir(path)

        with patch("bot.ai_help.sandbox.os.scandir", recording_scandir):
            result = self.sandbox.grep("ravennest", "LootRolls", path_glob="src/Game/*.cs")
            listed = self.sandbox.glob("ravennest", "src/Game/Sailing.cs")
        self.assertEqual([m["path"] for m in result["matches"]], ["src/Game/DungeonTask.cs"])
        self.assertEqual(listed, ["src/Game/Sailing.cs"])
        self.assertTrue(scanned)
        self.assertFalse([p for p in scanned if p.startswith("unrelated")], scanned)

    def test_folder_path_glob_searches_under_the_folder(self):
        result = self.sandbox.grep("ravennest", "LootRolls|exp", path_glob="src/Game")
        self.assertEqual(
            [m["path"] for m in result["matches"]],
            ["src/Game/DungeonTask.cs", "src/Game/Sailing.cs", "src/Game/Sailing.cs"],
        )
        self.assertEqual(self.sandbox.glob("ravennest", "src/Game/"), ["src/Game/DungeonTask.cs", "src/Game/Sailing.cs"])
        # A name without "/" still matches anywhere, and a wrong-case folder matches nothing
        self.assertEqual(self.sandbox.glob("ravennest", "Sailing.cs"), ["src/Game/Sailing.cs"])
        self.assertEqual(self.sandbox.grep("ravennest", "exp", path_glob="src/game/*.cs")["matches"], [])
        # Skipped and denied folders stay skipped when named directly
        write(self.nest, "bin/Debug/Out.cs", "LootRolls\n")
        self.assertEqual(self.sandbox.grep("ravennest", "LootRolls", path_glob="bin/Debug/*.cs")["matches"], [])
        self.assertEqual(self.sandbox.glob("ravennest", ".git/config"), [])

    def test_plain_files_are_never_resolved(self):
        calls: list[Path] = []
        real_resolve = Path.resolve

        def recording_resolve(path, *args, **kwargs):
            calls.append(path)
            return real_resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", recording_resolve):
            self.assertTrue(self.sandbox.grep("ravennest", "LootRolls")["matches"])
            self.assertTrue(self.sandbox.glob("ravennest", "**/*.cs"))
            self.assertTrue(self.sandbox.grep("ravennest", "LootRolls", path_glob="src/Game/*.cs")["matches"])
        self.assertEqual(calls, [])

    def test_binary_links_are_skipped_before_they_are_resolved(self):
        try:
            os.symlink(self.outside, self.nest / "src" / "escape.png")
            os.symlink(self.nest / "src" / "Game" / "Sailing.cs", self.nest / "src" / "inside.txt")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need extra privileges here")
        calls: list[str] = []
        real_resolve = Path.resolve

        def recording_resolve(path, *args, **kwargs):
            calls.append(path.name)
            return real_resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", recording_resolve):
            result = self.sandbox.grep("ravennest", "exp")
        self.assertNotIn("escape.png", calls)
        self.assertIn("inside.txt", calls)
        # A link to a readable file inside the repo is searched under its own name
        self.assertIn("src/inside.txt", [m["path"] for m in result["matches"]])

    def test_symlink_escapes_are_refused_with_a_path_prefix(self):
        try:
            os.symlink(self.outside, self.nest / "src" / "escape.txt")
            os.symlink(self.outside.parent, self.nest / "src" / "outdir", target_is_directory=True)
            os.symlink(self.bot / ".env", self.bot / "docs" / "env.md")
            os.symlink(self.bot / "bot" / "config.py", self.bot / "docs" / "config.md")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need extra privileges here")
        self.assertEqual(self.sandbox.glob("ravennest", "src/escape.txt"), [])
        self.assertEqual(self.sandbox.glob("ravennest", "src/outdir/secret.txt"), [])
        self.assertEqual(self.sandbox.grep("ravennest", "top secret", path_glob="src/escape.txt")["matches"], [])
        self.assertEqual(self.sandbox.grep("ravennest", "top secret", path_glob="src/outdir/*.txt")["matches"], [])
        self.assertEqual(self.sandbox.grep("ravennest", "top secret", path_glob="src/outdir")["matches"], [])
        # Links inside the allowlist can't expose files outside it
        self.assertEqual(self.sandbox.grep("channelbot_docs", "hunter2|API_KEY")["matches"], [])
        self.assertEqual(self.sandbox.grep("channelbot_docs", "hunter2|API_KEY", path_glob="docs/*.md")["matches"], [])
        self.assertEqual(self.sandbox.glob("channelbot_docs", "docs/*.md"), ["docs/architecture.md"])

    def test_channelbot_docs_prefix_is_narrowed_to_the_allowlist(self):
        self.assertEqual(self.sandbox.glob("channelbot_docs", "bot/*/*.py"), ["bot/cogs/redeem_rf.py"])
        self.assertEqual(self.sandbox.grep("channelbot_docs", "API_KEY", path_glob="bot/*.py")["matches"], [])
        self.assertEqual(self.sandbox.glob("channelbot_docs", "data/*.json"), ["data/item_values.json"])
        self.assertEqual(self.sandbox.glob("channelbot_docs", "docs/architecture.md"), ["docs/architecture.md"])

    def test_whole_text_prefilter_only_for_line_local_patterns(self):
        for pattern in (r"LootRolls\s*=", r"\bFoo\(", "(?i)thorn", "a|b"):
            with self.subTest(pattern=pattern):
                self.assertTrue(grep_worker.whole_text_prefilter(re.compile(pattern)))
        for pattern in ("^Foo", "Foo$", "(?<=x)y", "(?!x)y", "(?s)a.*b", "[^;]*x", r"\Dx", r"a\nb"):
            with self.subTest(pattern=pattern):
                self.assertFalse(grep_worker.whole_text_prefilter(re.compile(pattern)))
        # Anchors still work line by line, with Windows line endings too
        (self.nest / "crlf.txt").write_bytes(b"first\r\nsecond line\r\n")
        self.assertEqual(
            [m["line"] for m in self.sandbox.grep("ravennest", "line$|^first", path_glob="crlf.txt")["matches"]],
            [1, 2],
        )



class SandboxWalkCacheTests(unittest.TestCase):
    """The cached file list of a git clone: reused, and refreshed when the checkout changes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "RavenNest"
        __ = make_repo(self.repo, {"src/Exp.cs": "int DropRoll() => 100;\n"})
        self.sandbox = SourceSandbox.from_paths(ravennest=self.repo)

    def tearDown(self):
        self.tmp.cleanup()

    def paths(self, pattern: str) -> list[str]:
        return [m["path"] for m in self.sandbox.grep("ravennest", pattern)["matches"]]

    def test_list_is_cached_until_head_changes_or_invalidated(self):
        self.assertEqual(self.paths("DropRoll"), ["src/Exp.cs"])
        scans: list[int] = []
        real_scan = SourceSandbox._scan

        def counting_scan(sandbox, root, starts):
            scans.append(1)
            return real_scan(sandbox, root, starts)

        with patch.object(SourceSandbox, "_scan", counting_scan):
            self.assertEqual(self.paths("DropRoll"), ["src/Exp.cs"])
            self.assertEqual(self.sandbox.glob("ravennest", "src/*.cs"), ["src/Exp.cs"])
        self.assertEqual(scans, [])

        # A file written outside git is not seen until the list is refreshed
        write(self.repo, "src/Loose.cs", "int DropRoll2;\n")
        self.assertEqual(self.paths("DropRoll"), ["src/Exp.cs"])
        self.sandbox.invalidate("ravennest")
        self.assertEqual(self.paths("DropRoll"), ["src/Exp.cs", "src/Loose.cs"])

        # A new commit (what a sync does) changes HEAD and the index
        __ = commit(self.repo, {"src/New.cs": "int DropRoll3;\n"}, "more")
        self.assertEqual(self.paths("DropRoll"), ["src/Exp.cs", "src/Loose.cs", "src/New.cs"])

        # The cache also expires
        write(self.repo, "src/Later.cs", "int DropRoll4;\n")
        with patch("bot.ai_help.sandbox.WALK_CACHE_SECONDS", -1):
            self.assertIn("src/Later.cs", self.paths("DropRoll"))

    def test_deleted_cached_file_is_skipped(self):
        self.assertEqual(self.paths("DropRoll"), ["src/Exp.cs"])
        (self.repo / "src" / "Exp.cs").unlink()
        self.assertEqual(self.paths("DropRoll"), [])

    def test_ref_grep_path_glob_and_long_lines(self):
        __ = commit(self.repo, {
            "src/Deep/Nested/Rules.cs": "int SailExp = 25;\n",
            "data/items.json": '{"name":"x","stat":1},' * 40_000 + '{"name":"Thorn Ring"}',
        }, "rules")
        # A name without "/" matches anywhere, not only at the root
        found = self.sandbox.grep("ravennest", "SailExp", path_glob="Rules.cs", ref="HEAD")
        self.assertEqual([m["path"] for m in found["matches"]], ["src/Deep/Nested/Rules.cs"])
        found = self.sandbox.grep("ravennest", "SailExp", path_glob="src/Deep", ref="HEAD")
        self.assertEqual([m["path"] for m in found["matches"]], ["src/Deep/Nested/Rules.cs"])
        # The snippet of a one-line JSON file comes from git's column, around the match
        start = time.monotonic()
        [match] = self.sandbox.grep("ravennest", "Thorn Ring|zzz.*qqq", ref="HEAD")["matches"]
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(match["path"], "data/items.json")
        self.assertIn("Thorn Ring", match["text"])
        self.assertTrue(match["text"].startswith("…"))
        self.assertLessEqual(len(match["text"]), 241)
        [short] = self.sandbox.grep("ravennest", "DropRoll", ref="HEAD")["matches"]
        self.assertEqual(short["text"], "int DropRoll() => 100;")


class SafeEvalTests(unittest.TestCase):
    def test_arithmetic_and_math(self):
        self.assertEqual(safe_eval("1 + 2 * 3 - 4 / 2"), 5.0)
        self.assertEqual(safe_eval("2 ** 10 // 3 % 7"), 341 % 7)
        self.assertAlmostEqual(safe_eval("math.sqrt(16) + math.log(math.e) + pi"), 5 + 3.141592653589793)
        self.assertEqual(safe_eval("floor(2.7) + math.ceil(2.1)"), 5)
        self.assertEqual(safe_eval("-3 if 2 > 1 else 3"), -3)
        self.assertEqual(safe_eval("1 < 2 < 3 and not False"), True)

    def test_lists_and_comprehensions(self):
        self.assertEqual(safe_eval("sum(math.floor(l / 10) * 100 for l in range(1, 51))"), 10500)
        self.assertEqual(safe_eval("[x * x for x in range(5) if x > 1]"), [4, 9, 16])
        self.assertEqual(safe_eval("max([3, 9, 2]) - min(3, 9, 2)"), 7)
        self.assertEqual(safe_eval("[1, 2, 3][-1] + len([1, 2]) + sorted([3, 1])[0]"), 6)
        self.assertEqual(safe_eval("[[a, b] for a in range(2) for b in range(2)][3]"), [1, 1])
        self.assertEqual(safe_eval("round(1 - (1 - 0.01) ** 100, 4)"), 0.634)

    def test_statements_and_strings(self):
        self.assertEqual(safe_eval("a = 3; b = a * 2; a + b"), 9)
        self.assertEqual(safe_eval("a = 3\nb = a * 2"), {"a": 3, "b": 6})
        self.assertEqual(safe_eval("import random; xs = ['a', 'b']; xs[1]"), "b")
        self.assertEqual(safe_eval("sorted(['b', 'a'])"), ["a", "b"])
        self.assertEqual(safe_eval("str(3) == '3'"), True)

    def test_random(self):
        names = ["ana", "bob", "cy"]
        self.assertIn(safe_eval("random.choice(['ana', 'bob', 'cy'])"), names)
        self.assertTrue(1 <= safe_eval("random.randint(1, 6)") <= 6)
        self.assertTrue(0 <= safe_eval("random.random()") < 1)
        self.assertTrue(2 <= safe_eval("random.uniform(2, 3)") <= 3)
        self.assertIn(safe_eval("random.randrange(0, 10, 5)"), (0, 5))
        self.assertEqual(sorted(safe_eval("random.sample(['ana', 'bob', 'cy'], 3)")), names)
        self.assertEqual(sorted(safe_eval("random.sample(range(5), k=5)")), list(range(5)))
        self.assertEqual(sorted(safe_eval("random.shuffle([3, 1, 2])")), [1, 2, 3])
        self.assertEqual(safe_eval("random.choices(['a', 'b'], [0, 1], k=3)"), ["b"] * 3)
        self.assertEqual(safe_eval("random.choices(['a', 'b'], weights=[1, 0])"), ["a"])
        self.assertEqual(safe_eval("xs = ['ana']; random.choice(xs)"), "ana")

    def test_random_misuse_is_refused(self):
        for expr in (
            "random.choice([])",
            "random.sample([1, 2], 3)",
            "random.seed(1.5)",
            "random.seed('a')",
            "random.seed(2 ** 300)",
            "random.choice('abc')",
            "random.randint(1, 6, k=2)",
            "random.choices([1], k=10 ** 9)",
            "random._inst",
        ):
            with self.subTest(expr=expr):
                with self.assertRaises(MathError):
                    safe_eval(expr)

    def test_dangerous_things_are_refused(self):
        for expr in (
            "__import__('os').system('echo hi')",
            "().__class__.__bases__[0].__subclasses__()",
            "open('x')",
            "eval('1')",
            "math.__dict__",
            "x",
            "(y := 3)",
            "[1] * 200000",
            "sum(range(3), start=1)",
            "import os",
            "import random as math",
            "import os as o",
            "from math import *",
            "math = 1",
            "_x = 1",
            "a.b = 1",
            "class A: pass",
            "with open('x') as f: pass",
            "global x",
            "def f():\n    yield 1\nlist(f())",
            "async def f(): pass",
            "'a' * 20000",
            "str(list(range(5000)))",
        ):
            with self.subTest(expr=expr):
                with self.assertRaises(MathError):
                    safe_eval(expr)

    def test_expensive_things_are_refused(self):
        for expr in (
            "9 ** 9 ** 9",
            "10 ** 100000",
            "range(10 ** 9)",
            "sum(sum(range(1000)) for i in range(100000) for j in range(100))",
            "math.factorial(100000)",
            "math.comb(10 ** 9, 5 * 10 ** 8)",
            "1 / 0",
            "x" * 3000,
        ):
            with self.subTest(expr=expr[:40]):
                with self.assertRaises(MathError):
                    safe_eval(expr)


PLAYERS = {"players": [
    {"name": "ana", "level": 40, "skills": {"mining": 3}},
    {"name": "Bob", "level": 90, "skills": {"mining": 7}},
    {"name": "cy", "level": 12, "skills": {}},
], "total": 3, "note": None}


class SafeEvalDataTests(unittest.TestCase):
    def ev(self, expr, results=None):
        return safe_eval(expr, results)

    def refused(self, *exprs, results=None):
        for expr in exprs:
            with self.subTest(expr=expr[:60]):
                with self.assertRaises(MathError):
                    self.ev(expr, results)

    def test_result_names(self):
        results = {"r1": PLAYERS}
        self.assertEqual(self.ev("r1['total'] + len(r1['players'])", results), 6)
        self.assertEqual(self.ev("r1['note'] is None", results), True)
        self.refused("r1")
        self.refused("r2", results=results)

    def test_results_are_not_mutable_through_scripts(self):
        results = {"r1": {"xs": [3, 1, 2]}}
        self.assertEqual(self.ev("xs = r1['xs']; sorted(xs); reversed(xs); set(xs); xs", results), [3, 1, 2])
        # Scripts may change their copy, but never the stored result
        self.assertEqual(self.ev("r1['xs'].append(4); r1['xs'].sort(); r1['xs'][0] = 9; r1", results),
                         {"xs": [9, 2, 3, 4]})
        self.ev("r1.update({'y': 1}); del r1['xs']", results)
        self.assertEqual(results, {"r1": {"xs": [3, 1, 2]}})

    def test_dicts(self):
        self.assertEqual(self.ev("{'a': 1, 'b': 2}['b']"), 2)
        self.assertEqual(self.ev("d = {'a': 1}; ('a' in d, 'z' in d, 'z' not in d)"), [True, False, True])
        self.assertEqual(self.ev("2 in [1, 2] and 'ell' in 'hello' and 3 not in [1]"), True)
        self.assertEqual(self.ev("{k: v * 2 for k, v in dict([['a', 1], ['b', 2]]).items()}"), {"a": 2, "b": 4})
        self.assertEqual(self.ev("{'a': {'b': [5, 6]}}['a']['b'][1]"), 6)
        self.assertEqual(self.ev("[None, True, False]"), [None, True, False])
        self.refused("{'a': 1}['b']", "{[[1]]: 2}", "{**{'a': 1}}", "{1: 2}[[1]]", "[1] in 5", "1 in 'abc'")

    def test_dicts_count_against_size_limits(self):
        self.refused(
            "dict([[i, 1] for i in range(100000)] + [[100001, 1]])",
            "d = {i: i for i in range(100000)}; e = {j: d for j in range(100000)}",
            "{i: i for i in range(100001)}",
        )

    def test_shared_structure_cannot_blow_up(self):
        self.refused(
            "x = [1]; x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x];"
            " x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x];"
            " x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x]; x = [x, x]; str(x)",
            "x = [1]; y = [1]; " + "x = [x, x]; y = [y, y]; " * 20 + "x == y",
            "x = {'a': 1}; " + "x = {'a': x, 'b': x}; " * 20 + "f'{x}'",
        )

    def test_new_builtins(self):
        cases = {
            "zip([1, 2, 3], 'ab')": [[1, "a"], [2, "b"]],
            "enumerate(['a', 'b'], 1)": [[1, "a"], [2, "b"]],
            "[i * x for i, x in enumerate([5, 6, 7])]": [0, 6, 14],
            "any([0, 0, 2])": True,
            "all([1, 0])": False,
            "any([])": False,
            "set([3, 1, 3, 2, 1])": [3, 1, 2],
            "len(set('hello'))": 4,
            "dict([['a', 1]])": {"a": 1},
            "dict()": {},
            "reversed([1, 2, 3])": [3, 2, 1],
            "filter(lambda x: x > 3, [1, 5, 2, 9])": [5, 9],
            "map(lambda x: x * 2, [1, 2])": [2, 4],
            "map(str, [1, 2])": ["1", "2"],
            "abs(-3) + abs(2.5)": 5.5,
            "divmod(17, 5)": [3, 2],
            "len({'a': 1}) + len('abc') + len([1])": 5,
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(self.ev(expr), expected)

    def test_builtin_misuse_is_refused(self):
        self.refused("zip(1, 2)", "set([[[1]]])", "dict([1, 2])", "divmod(1, 0)", "enumerate(5)", "map(1, [1])",
                     "len(5)", "any(3)")

    def test_lambdas_with_sorted_min_max_filter_map(self):
        results = {"r2": PLAYERS}
        self.assertEqual(
            self.ev("[p['name'] for p in sorted(r2['players'], key=lambda p: p['level'], reverse=True)[:2]]", results),
            ["Bob", "ana"],
        )
        self.assertEqual(self.ev("min(r2['players'], key=lambda p: p['level'])['name']", results), "cy")
        self.assertEqual(self.ev("max(r2['players'], key=lambda p: p['level'])['name']", results), "Bob")
        self.assertEqual(self.ev("max([], default=0)"), 0)
        self.assertEqual(self.ev("min([], default=None)"), None)
        self.assertEqual(self.ev("max(1, 5, 3, key=lambda x: -x)"), 1)
        self.assertEqual(self.ev("sorted(['bb', 'a', 'ccc'], key=len)"), ["a", "bb", "ccc"])
        self.assertEqual(self.ev("filter(lambda x: x > 3, [1, 5])"), [5])
        self.assertEqual(self.ev("map(lambda a, b: a + b, [1, 2], [10, 20])"), [11, 22])
        self.assertEqual(self.ev("n = 10; map(lambda x: x + n, [1, 2])"), [11, 12])
        self.assertEqual(self.ev("x = 100; map(lambda x: x + 1, [1, 2]) + [x]"), [2, 3, 100])
        self.assertEqual(self.ev("map(lambda r: sorted(r, key=lambda v: -v), [[1, 3], [2]])"), [[3, 1], [2]])

    def test_lambdas_are_values(self):
        self.assertEqual(self.ev("f = lambda x: x * 2; f(4)"), 8)
        self.assertEqual(self.ev("(lambda x, y=10: x + y)(1)"), 11)
        self.assertEqual(self.ev("fs = [lambda: 1, lambda: 2]; [f() for f in fs]"), [1, 2])
        self.assertEqual(self.ev("map(lambda x: lambda y: x + y, [1])[0](5)"), 6)
        self.assertEqual(repr(self.ev("lambda: 1")), "<function <lambda>>")
        self.assertEqual(self.ev("f = abs; f(-2)"), 2)

    def test_lambda_misuse_is_refused(self):
        self.refused(
            "sorted([1], key=lambda *a: 1)",
            "sorted([1], key=lambda **k: 1)",
            "sorted([1], key=lambda x, *, y: 1)",
            "sum([1], lambda: 1)",
            "len(lambda: 1)",
            "random.choice(lambda: 1)",
            "'a'.join(lambda: 1)",
            "map(lambda x: x, [1], lambda: 1)",
            "map(lambda _x: 1, [1])",
            "map(lambda x, y: 1, [1])",
            "(lambda x: x)()",
            "(lambda x: x)(1, 2)",
            "(lambda x: x)(y=1)",
            "{lambda: 1: 2}",
        )

    def test_lambdas_count_against_the_op_budget(self):
        self.refused(
            "map(lambda x: sum(map(lambda y: y * x, range(1000))), range(1000))",
            "sorted(range(100000), key=lambda x: sum(range(100)))",
            "filter(lambda x: len(map(lambda y: y, range(50000))) > 0, range(100))",
        )

    def test_keywords(self):
        self.assertEqual(self.ev("sorted([2, 1], reverse=True)"), [2, 1])
        self.refused("sorted([1], cmp=1)", "min([1], foo=1)", "max([1], reverse=True)", "round(1.5, ndigits=1)",
                     "sorted([2, 1], **{})")

    def test_string_methods(self):
        cases = {
            "'Ab'.lower()": "ab",
            "'Ab'.upper()": "AB",
            "'hello world'.title()": "Hello World",
            "'  x '.strip()": "x",
            "'xxaxx'.strip('x')": "a",
            "'a,b,c'.split(',')": ["a", "b", "c"],
            "'a b  c'.split()": ["a", "b", "c"],
            "'a,b,c'.split(',', 1)": ["a", "b,c"],
            "', '.join(['a', 'b'])": "a, b",
            "'aaa'.replace('a', 'b')": "bbb",
            "'aaa'.replace('a', 'b', 2)": "bba",
            "'abc'.startswith('ab')": True,
            "'abc'.endswith('bc')": True,
            "'abab'.count('ab')": 2,
            "'abc'.find('c')": 2,
            "'abc'.find('z')": -1,
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(self.ev(expr), expected)

    def test_list_and_dict_methods(self):
        self.assertEqual(self.ev("[5, 6, 7].index(6)"), 1)
        self.assertEqual(self.ev("[1, 2, 1].count(1)"), 2)
        self.assertEqual(self.ev("{'a': 1}.get('a')"), 1)
        self.assertEqual(self.ev("{'a': 1}.get('b')"), None)
        self.assertEqual(self.ev("{'a': 1}.get('b', 0)"), 0)
        self.assertEqual(self.ev("{'a': 1, 'b': 2}.keys()"), ["a", "b"])
        self.assertEqual(self.ev("{'a': 1, 'b': 2}.values()"), [1, 2])
        self.assertEqual(self.ev("{'a': 1}.items()"), [["a", 1]])
        self.assertEqual(self.ev("[k for k, v in {'a': 1, 'b': 2}.items() if v > 1]"), ["b"])
        self.refused("[1].index(2)")

    def test_other_methods_and_attributes_are_refused(self):
        self.refused(
            "d = {'a': 1}; d.clear()",
            "xs = [1]; xs.clear()",
            "d = {'a': 1}; d.popitem()",
            "'abc'.encode()",
            "'abc'.encode('utf-8')",
            "'abc'.__class__",
            "'abc'.__class__.__mro__",
            "'x'.__class__()",
            "().__class__",
            "().__class__()",
            "[].__len__()",
            "{}.__getitem__('a')",
            "'abc'._x()",
            "(1).real",
            "(1).bit_length()",
            "xs = [1]; xs.keys()",
            "'abc'.lower",
            "[].index.__self__",
            "math.floor.__call__(1)",
            "str.lower('A')",
            "getattr('a', 'upper')",
            "'%d' % 1",
            "'%s' % 'a'",
        )

    def test_string_building(self):
        self.assertEqual(self.ev("'a' + 'b'"), "ab")
        self.assertEqual(self.ev("'-' * 5"), "-----")
        self.assertEqual(self.ev("3 * 'ab'"), "ababab")
        self.assertEqual(self.ev("'-' * 0 + 'x'"), "x")
        self.assertEqual(self.ev("[1] + [2]"), [1, 2])
        self.assertEqual(len(self.ev("'a' * 10000")), 10000)
        self.refused(
            "'a' * 100000", "'a' * 10001", "'a' * 9999 + 'bb'", "('a' * 6000) + ('b' * 6000)", "'a' * 2.5",
            "'a' * 'b'", "'a' + 1", "1 + 'a'", "'a' - 'b'", "s = 'a' * 5000; s * 3", "'a' * 10 ** 12",
            "'ab'.replace('', 'x' * 5000)", "'a' * 3000 + ''.join(['b' * 3000] * 5)",
        )

    def test_fstrings(self):
        cases = {
            "f'hi'": "hi",
            "x = 1234567.891; f'{x:,.2f}'": "1,234,567.89",
            "x = 5; f'{x} + {x * 2} = {x + x * 2}'": "5 + 10 = 15",
            "f'{0.256:.1%}'": "25.6%",
            "f'{42:>6}|{42:<6}|{42:^6}|{42:06}'": "    42|42    |  42  |000042",
            "f'{\"ab\":*>5}'": "***ab",
            "f'{3:+d}'": "+3",
            "f'{1500:_}'": "1_500",
            "f'{12345.678:.3e}'": "1.235e+04",
            "f'{\"x\"!s:>3}'": "  x",
            "name = 'ana'; f'{name.title()} has {len([1, 2])}'": "Ana has 2",
            "f'{[1, 2]}'": "[1, 2]",
            "f'{None}'": "None",
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(self.ev(expr), expected)

    def test_disallowed_fstrings(self):
        self.refused(
            "f'{1:1000}'",
            "f'{1:101}'",
            "f'{1:>10000}'",
            "f'{1.5:.100f}'",
            "f'{1.5:.21f}'",
            "f'{1:{5}}'",
            "f'{1:{\"x\"}d}'",
            "f'{1!r}'",
            "f'{1!a}'",
            "f'{1=}'",
            "f'{\"a\"!r}'",
            "f'{[1]:>5}'",
            "f'{1:x}'",
            "f'{1:b}'",
            "f'{1:c}'",
            "f'{1:n}'",
            "f'{1:abc}'",
            "f'{__import__}'",
            "f'{(1).__class__}'",
            "f'{\"a\" * 5000}{\"b\" * 5000}{\"c\"}'",
            "f'{\"a\":>100}' * 200",
            "f'{10 ** 5000}'",
        )

    def test_output_is_truncated(self):
        tool = make_compute_tool()
        out = asyncio.run(tool.handler(expression="list(range(5000))"))["result"]
        self.assertTrue(out.startswith("[0, 1, 2"))
        self.assertIn("… (truncated, ", out)
        full = len(repr(list(range(5000))))
        self.assertTrue(out.endswith(f"{full} chars total)"))
        self.assertLessEqual(len(out), MAX_OUTPUT_CHARS + 60)
        self.assertEqual(asyncio.run(tool.handler(expression="1 + 1")), {"result": "2"})
        wide = make_compute_tool(max_output=16_000)
        out = asyncio.run(wide.handler(expression="list(range(5000))"))["result"]
        self.assertGreater(len(out), MAX_OUTPUT_CHARS + 60)
        self.assertLessEqual(len(out), 16_000 + 60)
        self.assertIn("Output is cut at 16000 characters", wide.description)
        self.assertIn(f"Output is cut at {MAX_OUTPUT_CHARS} characters", tool.description)

    def test_compute_tool_reads_loop_results_only_when_enabled(self):
        token = TOOL_RESULTS.set({"r1": {"total": 3}})
        try:
            self.assertEqual(asyncio.run(make_compute_tool(results=True).handler(expression="r1['total'] * 2")),
                             {"result": "6"})
            with self.assertRaises(MathError):
                asyncio.run(make_compute_tool().handler(expression="r1['total']"))
        finally:
            TOOL_RESULTS.reset(token)

    def test_tool_name_and_description(self):
        plain, named = make_compute_tool(), make_compute_tool(results=True)
        self.assertEqual(plain.name, "compute")
        self.assertNotIn("[r1]", plain.description)
        self.assertIn("[r1]", named.description)
        for tool in (plain, named):
            self.assertIn("random.choice", tool.description)
            self.assertIn("lambda", tool.description)
            self.assertIn("f'", tool.description)
            self.assertIn("def/return", tool.description)
            self.assertIn("game", tool.description)
            self.assertIn("15 seconds", tool.description)
            self.assertLess(len(tool.description), 4500)

    def test_misc_errors_are_math_errors(self):
        self.refused("'a' < 1", "[1] < 2", "None + 1", "(-8) ** 0.5", "int('a')", "sorted([1, 'a'])",
                     "-'a'", "range(3)[5]", "-" * 3000 + "1")

    def test_comprehension_unpacking(self):
        self.assertEqual(self.ev("[a + b for a, b in zip([1, 2], [10, 20])]"), [11, 22])
        self.refused("[a for a, b in [[1]]]", "[1 for a.b in [1]]")


def script(text: str):
    """The full result of a script, run in this process."""
    return lang.run_script(textwrap.dedent(text))


class ScriptStatementTests(unittest.TestCase):
    """Phase 3: blocks, functions, mutation, try/except, print."""

    def ev(self, text, results=None):
        return safe_eval(textwrap.dedent(text), results)

    def refused(self, *texts):
        for text in texts:
            with self.subTest(text=text[:60]):
                with self.assertRaises(MathError):
                    self.ev(text)

    def test_if_for_while(self):
        self.assertEqual(self.ev("""
            total = 0
            for i in range(10):
                if i % 2:
                    continue
                elif i == 8:
                    break
                else:
                    total += i
            total
        """), 0 + 2 + 4 + 6)
        self.assertEqual(self.ev("""
            n, steps = 27, 0
            while n != 1:
                n = n // 2 if n % 2 == 0 else 3 * n + 1
                steps += 1
            steps
        """), 111)
        self.assertEqual(self.ev("for x in []:\n    pass\nelse:\n    found = 'none'\nfound"), "none")
        self.assertEqual(self.ev("i = 0\nwhile i < 3:\n    i += 1\nelse:\n    i = -i\ni"), -3)
        self.assertEqual(self.ev("for a, (b, c) in [[1, [2, 3]]]:\n    pass\n[a, b, c]"), [1, 2, 3])

    def test_mutation(self):
        self.assertEqual(self.ev("""
            counts = {}
            for w in 'a b a c b a'.split():
                counts[w] = counts.get(w, 0) + 1
            counts
        """), {"a": 3, "b": 2, "c": 1})
        self.assertEqual(self.ev("xs = []\nfor i in range(4):\n    xs.append(i * i)\nxs.insert(0, -1); xs"),
                         [-1, 0, 1, 4, 9])
        self.assertEqual(self.ev("xs = [3, 1, 2]; xs.sort(reverse=True); xs.pop(0); xs.extend([7]); xs"), [2, 1, 7])
        self.assertEqual(self.ev("xs = [1, 2, 1]; xs.remove(1); xs.reverse(); xs"), [1, 2])
        self.assertEqual(self.ev("d = {'a': [1]}; d['a'] += [2]; d.setdefault('b', []).append(3); d"),
                         {"a": [1, 2], "b": [3]})
        self.assertEqual(self.ev("d = {'a': 1, 'b': 2}; del d['a']; d.update({'c': 3}); d.pop('b'); d"), {"c": 3})
        self.assertEqual(self.ev("xs = [1, 2]; ys = xs.copy(); ys.append(3); [xs, ys]"), [[1, 2], [1, 2, 3]])
        self.assertEqual(self.ev("a, b = 1, 2\na, b = b, a\n[a, b]"), [2, 1])
        self.assertEqual(self.ev("x = y = 5; x + y"), 10)
        self.refused("xs = [1]; xs[5] = 1", "xs = [1]; xs[0:1] = [2]", "s = 'ab'; s[0] = 'x'", "d = {}; d['a'] += 1",
                     "a, b = [1]", "a, *b = [1, 2]", "xs = [1]; del xs[3]")

    def test_mutation_respects_size_limits(self):
        self.refused(
            "xs = []\nwhile True:\n    xs.append(1)",
            "xs = list(range(100000)); xs.extend([1])",
            "xs = [1]\nfor i in range(20):\n    xs.extend(xs)",
            "d = {}\nfor i in range(100001):\n    d[i] = i",
        )

    def test_functions(self):
        self.assertEqual(self.ev("""
            def fib(n):
                if n < 2:
                    return n
                return fib(n - 1) + fib(n - 2)
            [fib(i) for i in range(10)]
        """), [0, 1, 1, 2, 3, 5, 8, 13, 21, 34])
        self.assertEqual(self.ev("""
            def make_adder(n):
                def add(x):
                    return x + n
                return add
            add3 = make_adder(3)
            add3(4)
        """), 7)
        self.assertEqual(self.ev("def f(a, b=2):\n    return a * b\n[f(3), f(3, 4), f(b=5, a=1)]"), [6, 12, 5])
        self.assertEqual(self.ev("def f():\n    pass\nf()"), None)
        self.assertEqual(self.ev("def score(p):\n    return -p\nsorted([1, 3, 2], key=score)"), [3, 2, 1])
        self.assertEqual(self.ev("def f(x):\n    total = x\n    return total\nf(2); total = 9; f(1) + total"), 10)
        # Functions aren't part of the variables a script returns
        self.assertEqual(self.ev("def f():\n    return 1\nx = f()"), {"x": 1})

    def test_function_misuse_is_refused(self):
        self.refused(
            "def f(*a):\n    pass",
            "def f(**k):\n    pass",
            "def f(a, /):\n    pass",
            "def f(*, a):\n    pass",
            "def f(_a):\n    pass",
            "def _f():\n    pass",
            "def math():\n    pass",
            "@abs\ndef f():\n    pass",
            "def f(x):\n    return x\nf()",
            "def f(x):\n    return x\nf(1, 2)",
            "def f(x):\n    return x\nf(y=1)",
            "return 1",
            "break",
            "def f():\n    break\nfor i in [1]:\n    f()",
            "def f(n):\n    return f(n + 1)\nf(0)",
            "def f():\n    nonlocal x",
            "3()",
            "'a'()",
        )

    def test_try_except(self):
        self.assertEqual(self.ev("""
            try:
                x = {}['missing']
            except KeyError as e:
                x = 'no ' + e
            x
        """), "no 'missing'")
        self.assertEqual(self.ev("""
            out = []
            for v in ['1', 'x', '3']:
                try:
                    out.append(int(v))
                except ValueError:
                    out.append(0)
                else:
                    out.append('ok')
                finally:
                    out.append('|')
            out
        """), [1, "ok", "|", 0, "|", 3, "ok", "|"])
        self.assertEqual(self.ev("try:\n    1 / 0\nexcept ArithmeticError:\n    r = 'div'\nr"), "div")
        self.assertEqual(self.ev("try:\n    [][1]\nexcept (KeyError, IndexError):\n    r = 'idx'\nr"), "idx")
        self.assertEqual(self.ev("try:\n    undefined_name\nexcept Exception as e:\n    r = e\nr"),
                         "name 'undefined_name' is not defined")
        self.assertEqual(self.ev("try:\n    raise ValueError('bad')\nexcept ValueError as e:\n    r = e\nr"), "bad")
        self.assertEqual(self.ev("try:\n    random.choice([])\nexcept:\n    r = 1\nr"), 1)
        self.assertEqual(self.ev("""
            def check(x):
                if x < 0:
                    raise ValueError('negative')
                return x
            try:
                check(-1)
            except ValueError as e:
                r = e
            r
        """), "negative")

    def test_errors_a_script_cannot_catch(self):
        # Limits and refusals go past any except, so a script can't loop past them
        self.refused(
            "try:\n    while True:\n        pass\nexcept Exception:\n    pass",
            "try:\n    'a' * 100000\nexcept:\n    pass",
            "try:\n    ().__class__\nexcept:\n    pass",
            "def f(n):\n    return f(n + 1)\ntry:\n    f(0)\nexcept:\n    pass",
            "try:\n    xs = list(range(10 ** 9))\nexcept Exception:\n    pass",
            "try:\n    pass\nexcept OSError:\n    pass",
            "raise SystemExit()",
            "try:\n    1 / 0\nexcept KeyError:\n    pass",
            "try:\n    raise\nexcept ValueError:\n    pass",
        )

    def test_raise_and_assert(self):
        with self.assertRaisesRegex(MathError, "ValueError: bad"):
            self.ev("raise ValueError('bad')")
        with self.assertRaisesRegex(MathError, "AssertionError: x too small"):
            self.ev("x = 1\nassert x > 2, 'x too small'")
        with self.assertRaisesRegex(MathError, "KeyError"):
            self.ev("try:\n    {}['a']\nexcept KeyError:\n    raise")

    def test_print(self):
        out = script("for i in range(3):\n    print('row', i)")
        self.assertEqual(out.printed, "row 0\nrow 1\nrow 2\n")
        self.assertEqual(lang.format_output(out), {"printed": "row 0\nrow 1\nrow 2\n"})
        out = script("print('a', 'b', sep='-', end='!'); 5")
        self.assertEqual(lang.format_output(out), {"printed": "a-b!", "result": "5"})
        out = script("print(1)")
        self.assertEqual(lang.format_output(out), {"printed": "1\n"})
        out = script("for i in range(5000):\n    print('x' * 10)")
        self.assertTrue(out.printed_truncated)
        self.assertIn("(printed output truncated)", lang.format_output(out)["printed"])
        self.refused("print(1, file=None)", "print = 1")

    def test_imports(self):
        self.assertEqual(self.ev("from math import sqrt\nsqrt(9)"), 3.0)
        self.assertEqual(self.ev("from statistics import mean as avg\navg([1, 3])"), 2)
        self.assertEqual(self.ev("import time, statistics, itertools, game\n1"), 1)
        self.refused("from os import path", "from math import __dict__", "from math import *",
                     "from .math import floor", "import os.path")

    def test_lazy_next_any_all(self):
        self.assertEqual(self.ev("next(n for n in range(1, 100000) if n * n > 500)"), 23)
        self.assertEqual(self.ev("next((n for n in [1, 2] if n > 5), 'none')"), "none")
        self.assertEqual(self.ev("next([4, 5])"), 4)
        self.assertEqual(self.ev("any(x > 2 for x in range(100000))"), True)
        self.assertEqual(self.ev("all(x < 2 for x in range(100000))"), False)
        self.refused("next(n for n in [] if n)", "next([])")

    def test_more_builtins(self):
        cases = {
            "isinstance(3, int)": True,
            "isinstance(3.5, (int, float))": True,
            "isinstance('a', int)": False,
            "isinstance(True, int)": False,
            "isinstance({}, dict) and isinstance([], list)": True,
            "bool(0), bool([1])": [False, True],
            "tuple('ab')": ["a", "b"],
            "pow(2, 10)": 1024,
            "chr(65) + str(ord('a'))": "A97",
            "int('42') + int('ff', 16) + int(2.9)": 42 + 255 + 2,
            "float('1.5')": 1.5,
            "{1, 2, 2}": [1, 2],
            "len({x % 3 for x in range(10)})": 3,
            "filter(None, [0, 1, '', 'a'])": [1, "a"],
            "'7'.zfill(3) + '|' + 'ab'.rjust(4, '.') + '|' + 'ab'.ljust(3) + '|' + 'x'.center(3, '*')": "007|..ab|ab |*x*",
            "'12'.isdigit(), 'ab'.isalpha(), 'a1'.isalnum()": [True, True, True],
            "'a\\nb'.splitlines() + 'a,b,c'.rsplit(',', 1)": ["a", "b", "a,b", "c"],
            "'  x'.lstrip() + 'y  '.rstrip() + 'hi there'.capitalize()": "xyHi there",
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(self.ev(expr), expected)
        self.refused("isinstance(1, abs)", "'a'.rjust(100000)", "'a'.zfill(5000)", "int('1' * 5000)")


class ScriptModuleTests(unittest.TestCase):
    """Phase 4: statistics, itertools, time and game."""

    def test_statistics(self):
        self.assertEqual(safe_eval("statistics.mean([1, 2, 3, 4])"), 2.5)
        self.assertEqual(safe_eval("statistics.median([5, 1, 3])"), 3)
        self.assertEqual(safe_eval("statistics.mode(['a', 'b', 'a'])"), "a")
        self.assertAlmostEqual(safe_eval("statistics.stdev([2, 4, 4, 4, 5, 5, 7, 9])"), 2.138, places=3)
        self.assertEqual(safe_eval("statistics.pstdev([2, 4, 4, 4, 5, 5, 7, 9])"), 2.0)
        self.assertEqual(safe_eval("statistics.quantiles([1, 2, 3, 4, 5, 6, 7, 8], n=4)"), [2.25, 4.5, 6.75])
        for expr in ("statistics.mean([])", "statistics.mean(['a'])", "statistics.quantiles([1, 2], n=10 ** 6)",
                     "statistics.correlation([1], [2])"):
            with self.subTest(expr=expr), self.assertRaises(MathError):
                safe_eval(expr)
        self.assertEqual(safe_eval("try:\n    statistics.stdev([1])\nexcept ValueError:\n    r = 'few'\nr"), "few")

    def test_itertools(self):
        self.assertEqual(safe_eval("itertools.accumulate([1, 2, 3])"), [1, 3, 6])
        self.assertEqual(safe_eval("itertools.accumulate([1, 2, 3], lambda a, b: a * b, initial=10)"), [10, 10, 20, 60])
        self.assertEqual(safe_eval("itertools.accumulate([3, 1, 5], max)"), [3, 3, 5])
        self.assertEqual(safe_eval("itertools.combinations('abc', 2)"), [["a", "b"], ["a", "c"], ["b", "c"]])
        self.assertEqual(len(safe_eval("itertools.permutations(range(4))")), 24)
        self.assertEqual(safe_eval("itertools.product([0, 1], repeat=2)"), [[0, 0], [0, 1], [1, 0], [1, 1]])
        self.assertEqual(safe_eval("itertools.chain([1], 'ab')"), [1, "a", "b"])
        self.assertEqual(safe_eval("itertools.pairwise([1, 2, 3])"), [[1, 2], [2, 3]])
        for expr in ("itertools.permutations(range(20))", "itertools.product(range(100), repeat=5)",
                     "itertools.count()", "itertools.cycle([1])"):
            with self.subTest(expr=expr), self.assertRaises(MathError):
                safe_eval(expr)

    def test_time(self):
        self.assertEqual(safe_eval("time.parse('2026-01-01T00:00:00Z')"), 1767225600.0)
        self.assertEqual(safe_eval("time.parse('2026-01-01T02:00:00+02:00')"), 1767225600.0)
        self.assertEqual(safe_eval("time.parse('2026-01-01 00:00:00')"), 1767225600.0)
        self.assertEqual(safe_eval("time.iso(1767225600)"), "2026-01-01T00:00:00Z")
        self.assertAlmostEqual(safe_eval("time.now()"), _time.time(), delta=5)
        self.assertAlmostEqual(safe_eval("time.time()"), _time.time(), delta=5)
        self.assertTrue(safe_eval("time.since('2020-01-01T00:00:00Z') > 0"))
        self.assertTrue(safe_eval("time.until(time.now() + 100) > 90"))
        cases = {
            "time.duration(3 * 3600 + 12 * 60 + 5)": "3h 12m",
            "time.duration(45)": "45s",
            "time.duration(2 * 86400 + 4 * 3600 + 59)": "2d 4h",
            "time.duration(3600 + 5)": "1h",
            "time.duration(3661, parts=3)": "1h 1m 1s",
            "time.duration(-90)": "-1m 30s",
            "time.duration(0)": "0s",
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(safe_eval(expr), expected)
        for expr in ("time.parse('yesterday')", "time.parse(5)", "time.duration(inf)", "time.sleep(1)",
                     "time.iso(10 ** 20)", "time.duration(5, parts=0)"):
            with self.subTest(expr=expr), self.assertRaises(MathError):
                safe_eval(expr)

    def test_game(self):
        from ravenpy import experience_for_level

        self.assertEqual(safe_eval("game.exp_for_level(2)"), experience_for_level(2))
        self.assertEqual(safe_eval("game.exp_for_level(500)"), experience_for_level(500))
        self.assertEqual(safe_eval("game.exp_between(1, 1)"), 0)
        self.assertEqual(safe_eval("game.exp_between(10, 12)"), experience_for_level(11) + experience_for_level(12))
        self.assertEqual(safe_eval("game.exp_between(12, 10)"), -safe_eval("game.exp_between(10, 12)"))
        self.assertEqual(safe_eval("game.max_level"), 999)
        self.assertEqual(safe_eval("game.exp_between(1, 999)"), sum(experience_for_level(n) for n in range(2, 1000)))
        values = json.loads(Path("data/item_values.json").read_text(encoding="utf-8"))
        name, value = next(iter(values.items()))
        self.assertEqual(safe_eval(f"game.item_value({name.upper()!r})"), value)
        self.assertIsNone(safe_eval("game.item_value('no such item')"))
        for expr in ("game.exp_for_level(0)", "game.exp_for_level(1000)", "game.exp_for_level(1.5)",
                     "game.item_value(5)", "game.load()"):
            with self.subTest(expr=expr), self.assertRaises(MathError):
                safe_eval(expr)

    def test_game_level_helpers(self):
        from ravenpy import experience_for_level

        self.assertEqual(safe_eval("game.exp_to_next(1)"), experience_for_level(2))
        self.assertEqual(safe_eval("game.exp_to_next(998)"), experience_for_level(999))
        self.assertEqual(safe_eval("game.level_for_exp(game.exp_between(1, 50))"), 50)
        self.assertEqual(safe_eval("game.level_for_exp(game.exp_between(1, 50) - 1)"), 49)
        self.assertEqual(safe_eval("game.level_for_exp(0, start=10)"), 10)
        self.assertEqual(safe_eval("game.level_for_exp(10 ** 30)"), 999)
        self.assertTrue(safe_eval(
            "L = game.level_for_exp(123456, start=7)\n"
            "game.exp_between(7, L) <= 123456 < game.exp_between(7, L + 1)"
        ))
        for expr in ("game.exp_to_next(999)", "game.level_for_exp(-1)", "game.level_for_exp(5, start=0)"):
            with self.subTest(expr=expr), self.assertRaises(MathError):
                safe_eval(expr)

    def test_time_days(self):
        self.assertEqual(safe_eval("time.weekday('2026-12-06T23:59:00Z')"), "Sunday")
        self.assertEqual(safe_eval("time.day_start('2026-12-06T10:30:00Z')"), safe_eval("time.parse('2026-12-06')"))
        self.assertIsInstance(safe_eval("time.weekday()"), str)

    def test_seed(self):
        self.assertTrue(safe_eval("random.seed(5); a = random.random(); random.seed(5); a == random.random()"))
        self.assertEqual(safe_eval("random.seed(7); random.randint(1, 10 ** 9)"),
                         safe_eval("random.seed(7); random.randint(1, 10 ** 9)"))
        result = lang.run_script("random.randint(1, 10 ** 9)")
        self.assertIsNotNone(result.seed)
        out = lang.format_output(result)
        self.assertIn(f"random.seed({result.seed})", out["random_seed"])
        # The reported seed repeats the run
        again = lang.run_script(f"random.seed({result.seed})\nrandom.randint(1, 10 ** 9)")
        self.assertEqual(again.value, result.value)
        # No seed is reported when nothing random was used, and a seed doesn't carry over
        self.assertNotIn("random_seed", lang.format_output(lang.run_script("1 + 1")))
        lang.run_script("random.seed(1)")
        self.assertIsNone(lang.run_script("1").seed)
        firsts = {lang.run_script("random.random()").value for _ in range(3)}
        self.assertEqual(len(firsts), 3)

    def test_collections(self):
        self.assertEqual(safe_eval("collections.Counter('abracadabra')"), {"a": 5, "b": 2, "r": 2, "c": 1, "d": 1})
        self.assertEqual(list(safe_eval("collections.Counter(['x', 'y', 'y'])")), ["y", "x"])
        self.assertEqual(safe_eval("from collections import Counter\nCounter([1, 2, 2]).most_common(1)"), [[2, 2]])
        self.assertEqual(safe_eval("{'a': 1, 'b': 3}.most_common()"), [["b", 3], ["a", 1]])
        self.assertEqual(safe_eval("collections.Counter({'a': 2, 'b': 5})"), {"b": 5, "a": 2})
        self.assertEqual(safe_eval("collections.Counter()"), {})
        for expr in ("collections.Counter([[[1]]])", "collections.Counter({'a': 'x'})", "collections.deque([1])",
                     "collections.defaultdict(5)"):
            with self.subTest(expr=expr), self.assertRaises(MathError):
                safe_eval(expr)

    def test_re(self):
        cases = {
            r"re.findall(r'\d+', 'a1 b22 c333')": ["1", "22", "333"],
            r"re.findall(r'(\w)=(\d)', 'a=1 b=2')": [["a", "1"], ["b", "2"]],
            r"m = re.search(r'(\d+)-(?P<b>\d+)', 'part 6-2'); [m[0], m[1], m['b'], m.group(2), m.group(1, 2)]":
                ["6-2", "6", "2", "2", ["6", "2"]],
            r"m = re.search(r'(\d+)-(?P<b>\d+)', 'part 6-2'); [m.groups(), m.groupdict(), m.span(), m.start('b'), m.end()]":
                [["6", "2"], {"b": "2"}, [5, 8], 7, 8],
            r"re.search(r'x(y)?', 'x').groups('-')": ["-"],
            r"re.search('z', 'abc')": None,
            r"re.match('b', 'abc')": None,
            r"re.fullmatch(r'\d+', '123')[0]": "123",
            r"[m[0] for m in re.finditer(r'\d', 'a1b2')]": ["1", "2"],
            r"re.split(r',\s*', 'a, b,c')": ["a", "b", "c"],
            r"re.split(',', 'a,b,c', maxsplit=1)": ["a", "b,c"],
            r"re.sub(r'(a)', r'<\1>', 'banana', count=2)": "b<a>n<a>na",
            r"re.sub(r'(?P<d>\d)', r'[\g<d>]', 'a1')": "a[1]",
            r"re.sub(r'\d', lambda m: str(int(m[0]) * 2), 'a1b2')": "a2b4",
            r"re.findall('a', 'aA', flags=re.I)": ["a", "A"],
            "from re import IGNORECASE\nre.findall('A', 'aA', flags=IGNORECASE)": ["a", "A"],
            r"re.findall('^b', 'a\nb', flags=re.M | re.S)": ["b"],
            "[5 | 2, 6 & 3, 6 ^ 3]": [7, 2, 5],
            r"re.escape('a.b')": r"a\.b",
            r"m = re.search('(a)', 'a'); n = copy.copy(m); n.group(1)": "a",
            r"isinstance(re.search('a', 'a'), dict)": True,
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(safe_eval(expr), expected)
        for expr in (
            "re.compile('a')", "re.search('(', 'a')", "re.search('a', 'a', flags=re.VERBOSE)",
            "re.search('a', 'a', flags=256)", "re.search('a' * 1001, 'a')", "re.search('a', 5)",
            "re.sub('', 'x' * 5000, 'a' * 5)", r"re.sub('a', r'\9', 'a')", "re.sub('a', lambda m: 1, 'a')",
            "re.search('a', 'a').group(3)", "re.search('a', 'a').__class__", "re.search('a', 'a').re",
        ):
            with self.subTest(expr=expr), self.assertRaises(MathError):
                safe_eval(expr)

    def test_json_bisect_functools_copy(self):
        cases = {
            "json.loads(json.dumps({'a': [1, 2.5, None, True]}))": {"a": [1, 2.5, None, True]},
            "json.dumps({'b': 1, 'a': 2}, sort_keys=True)": '{"a": 2, "b": 1}',
            "json.dumps([1], indent=2)": "[\n  1\n]",
            "json.loads('\"é\"')": "é",
            "xs = [1, 3, 5]; [bisect.bisect_left(xs, 3), bisect.bisect_right(xs, 3), bisect.bisect(xs, 4)]": [1, 2, 2],
            "xs = [1, 3, 5]; bisect.insort(xs, 4); xs": [1, 3, 4, 5],
            "ps = [[1, 'a'], [5, 'b']]; bisect.bisect_left(ps, 3, key=lambda p: p[0])": 1,
            "functools.reduce(lambda a, b: a * b, [1, 2, 3, 4])": 24,
            "functools.reduce(lambda a, b: a + b, [], 7)": 7,
            "xs = [[1]]; ys = copy.deepcopy(xs); ys[0].append(2); [xs, ys]": [[[1]], [[1, 2]]],
            "xs = [[1]]; ys = copy.copy(xs); ys[0].append(2); xs": [[1, 2]],
            "f = copy.deepcopy([abs, lambda x: x]); f[0](-2) + f[1](1)": 3,
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(safe_eval(expr), expected)
        for expr in (
            "json.loads('[' * 200 + ']' * 200)", "json.loads('nope')", "json.dumps([abs])", "json.dumps(1, indent=99)",
            "xs = [1]; xs.append(xs); json.dumps(xs)", "bisect.bisect_left('abc', 'b')", "bisect.insort('ab', 'c')", "1.5 | 2", "'a' | 'b'", "1 << 5",
            "functools.reduce(lambda a, b: a, [])", "functools.reduce(1, [1])", "functools.lru_cache(abs)",
            "copy = 1",
        ):
            with self.subTest(expr=expr), self.assertRaises(MathError):
                safe_eval(expr)

    def test_repr_type_table_format(self):
        cases = {
            "repr('a')": "'a'",
            "repr([1, 'b'])": "[1, 'b']",
            "[type(1) == int, type(1.5) == float, type(True) == bool, type('') == str]": [True] * 4,
            "[type([]) == list, type((1,)) == list, type({}) == dict, type(None), type(abs), type(lambda: 1)]":
                [True, True, True, "NoneType", "function", "function"],
            "isinstance(2, type(1))": True,
            "table([['name', 'n'], ['a', 1], ['b', 22]])": "| name | n |\n| --- | ---: |\n| a | 1 |\n| b | 22 |",
            "table([{'name': 'a|b', 'n': 1}, {'name': 'c', 'x': None}])":
                "| name | n | x |\n| --- | ---: | --- |\n| a\\|b | 1 |  |\n| c |  |  |",
            "table([[1]], headers=['h'])": "| h |\n| ---: |\n| 1 |",
            "table([], headers=['a', 'b'])": "| a | b |\n| --- | --- |",
            "table([['a', 'b'], [1]])": "| a | b |\n| ---: | --- |\n| 1 |  |",
            "'{} has {n:,} exp ({:.1%})'.format('ana', 0.256, n=12345)": "ana has 12,345 exp (25.6%)",
            "'{1}{0}{1}'.format('a', 'b')": "bab",
            "'{{}} {x!s:>3}'.format(x=1)": "{}   1",
            "'abc'.format()": "abc",
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(safe_eval(expr), expected)
        for expr in (
            "table([['a'], [1, 2]])", "table([])", "table(5)", "table([[]])",
            "'{0.__class__}'.format(1)", "'{0[0]}'.format([1])", "'{!r}'.format(1)", "'{:{}}'.format(1, 5)",
            "'{}{0}'.format(1)", "'{}{}'.format(1)", "'{x}'.format(y=1)", "'{_x}'.format(_x=1)", "'{:abc}'.format(1)",
            "'{:>200}'.format(1)", "'{}'.format('a' * 6000) + 'b' * 6000", "'{'.format(1)",
        ):
            with self.subTest(expr=expr), self.assertRaises(MathError):
                safe_eval(expr)

    def test_modules_are_not_values(self):
        for expr in ("math", "x = random", "[time]", "game = 1", "statistics.__name__"):
            with self.subTest(expr=expr), self.assertRaises(MathError):
                safe_eval(expr)
        # A module function is a value, like a builtin
        self.assertEqual(safe_eval("f = math.floor; f(2.7)"), 2)


class ComputePoolTests(AsyncTestCase):
    """The worker processes: limits, recovery, and not blocking the event loop."""

    @classmethod
    def setUpClass(cls):
        cls.pool = ComputePool(size=2, timeout=2, memory_mb=300, max_waiting=2, game_data=game_data())

    @classmethod
    def tearDownClass(cls):
        cls.pool.close()

    async def test_runs_scripts_with_worker_limits(self):
        self.assertEqual(await self.pool.run("1 + 2"), {"result": "3"})
        # Worker limits are bigger than in-process ones
        out = await self.pool.run("len(list(range(500000)))")
        self.assertEqual(out, {"result": "500000"})
        self.assertEqual(await self.pool.run("def f(n):\n    return 0 if n == 0 else 1 + f(n - 1)\nf(199)"),
                         {"result": "199"})
        self.assertEqual(await self.pool.run("r1['a'] + 1", {"r1": {"a": 41}}), {"result": "42"})
        self.assertEqual(await self.pool.run("game.exp_between(1, 2)"), {"result": str(safe_eval("game.exp_for_level(2)"))})
        with self.assertRaisesRegex(ComputeError, "Recursion too deep"):
            await self.pool.run("def f(n):\n    return f(n + 1)\nf(0)")
        with self.assertRaisesRegex(ComputeError, "KeyError"):
            await self.pool.run("{}['a']")

    async def test_a_long_script_does_not_block_the_loop(self):
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.05)
                ticks += 1

        task = asyncio.create_task(ticker())
        started = _time.monotonic()
        try:
            with self.assertRaisesRegex(ComputeError, "stopped after 2 seconds"):
                await self.pool.run("while True:\n    pass")
        finally:
            task.cancel()
        self.assertGreaterEqual(_time.monotonic() - started, 1.9)
        self.assertGreater(ticks, 25)
        # The killed worker is replaced
        self.assertEqual(await self.pool.run("2 * 21"), {"result": "42"})

    async def test_memory_limit(self):
        with self.assertRaisesRegex(ComputeError, "over 300 MB"):
            await self.pool.run("xs = []\nwhile True:\n    xs.append('x' * 99999)")
        self.assertEqual(await self.pool.run("1"), {"result": "1"})

    async def test_cancelling_kills_the_script(self):
        task = asyncio.create_task(self.pool.run("while True:\n    pass"))
        await asyncio.sleep(0.3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        started = _time.monotonic()
        self.assertEqual(await self.pool.run("3"), {"result": "3"})
        self.assertLess(_time.monotonic() - started, 1.5)

    async def test_scripts_queue_and_overflow_is_refused(self):
        slow = "x = time.now()\nwhile time.now() - x < 0.6:\n    pass\n1"
        started = _time.monotonic()
        # Two run at once, two wait, and a fifth is refused
        jobs = [asyncio.create_task(self.pool.run(slow)) for _ in range(4)]
        await asyncio.sleep(0.2)
        with self.assertRaisesRegex(ComputeError, "Too many scripts"):
            await self.pool.run("1")
        self.assertEqual(await asyncio.gather(*jobs), [{"result": "1"}] * 4)
        self.assertGreaterEqual(_time.monotonic() - started, 1.1)

    async def test_crashed_worker_is_reported_and_replaced(self):
        worker = self.pool._checkout()
        worker.kill()
        self.pool._checkin(worker, healthy=True)
        self.assertEqual(await self.pool.run("5"), {"result": "5"})

    async def test_compute_tool_runs_and_states_its_timeout(self):
        tool = make_compute_tool(pool=self.pool)
        self.assertEqual(await tool.handler(expression="1 + 1"), {"result": "2"})
        self.assertIn("2 seconds", tool.description)

    async def test_worker_reports_seed_and_honours_output_cap(self):
        out = await self.pool.run("random.randint(1, 10 ** 9)")
        seed = out["random_seed"].split()[0]
        again = await self.pool.run(f"random.seed({seed})\nrandom.randint(1, 10 ** 9)")
        self.assertEqual(again["result"], out["result"])
        self.assertNotIn("random_seed", await self.pool.run("1"))
        short = await self.pool.run("'x' * 20000")
        long = await self.pool.run("'x' * 20000", max_output=30_000)
        self.assertIn("truncated", short["result"])
        self.assertEqual(long["result"], repr("x" * 20000))

    async def test_compute_tool_sends_only_referenced_results(self):
        sent = []
        real_run = self.pool.run

        async def spy(script, results=None):
            sent.append(results)
            return await real_run(script, results)

        token = TOOL_RESULTS.set({"r1": {"a": 1}, "r2": {"b": 2}, "r10": {"c": 3}})
        try:
            with patch.object(self.pool, "run", spy):
                tool = make_compute_tool(results=True, pool=self.pool)
                self.assertEqual(await tool.handler(expression="r1['a'] + r10['c']"), {"result": "4"})
                with self.assertRaises(MathError):
                    await tool.handler(expression="1 / 0")
        finally:
            TOOL_RESULTS.reset(token)
        self.assertEqual(sent[0], {"r1": {"a": 1}, "r10": {"c": 3}})
        self.assertIsNone(sent[1])


class SandboxHistoryTests(unittest.TestCase):
    """Read-only git history access on game repos (refs, log, diff, read/glob/grep at ref)."""

    @classmethod
    def setUpClass(cls):
        # The tests only read these repos, so they are built once: each git command
        # takes ~75 ms on Windows, and building them took ~2.5 s per test.
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.legacy = base / "Ravenfall-Legacy"
        cls.nest = base / "RavenNest"
        cls.bot = base / "channelbot"

        # Legacy repo: v0.9.6 -> hotfix side-branch v0.9.6.2a -> v0.9.8 (HEAD) -> unreleased commit on main
        cls.sha_v096 = make_repo(
            cls.legacy,
            {
                "Assets/Scripts/Combat.cs": "float ArmorMitigation(float a) => a / (a + 100f);\n",
                "Assets/Scripts/OldOnly.cs": "// removed later\nint OldConst = 42;\n",
                "Assets/Scripts/RenamedOld.cs": (
                    "namespace Ravenfall.Sailing {\n"
                    "  public static class SailingRules {\n"
                    "    public static int SailingExp(int lvl) => lvl * 10;\n"
                    "  }\n"
                    "}\n"
                ),
                "Assets/Sprites/icon.png": "PNG",
            },
            message="initial combat formula",
            date="2026-10-01T12:00:00Z",
        )
        __ = git(cls.legacy, "tag", "v0.9.6.0a-alpha")

        # Side-branch hotfix tag committed before v0.9.8
        __ = git(cls.legacy, "checkout", "-q", "-b", "hotfix-096")
        cls.sha_hotfix = commit(
            cls.legacy,
            {"Assets/Scripts/Combat.cs": "float ArmorMitigation(float a) => a / (a + 120f);\n"},
            message="hotfix 0.9.6.2a armor tweak",
            date="2026-11-01T12:00:00Z",
        )
        __ = git(cls.legacy, "tag", "v0.9.6.2a-alpha")

        # Back on main: rename, delete, update formula for v0.9.8
        __ = git(cls.legacy, "checkout", "-q", "main")
        (cls.legacy / "Assets/Scripts/OldOnly.cs").unlink()
        (cls.legacy / "Assets/Scripts/RenamedOld.cs").rename(cls.legacy / "Assets/Scripts/SailingFormula.cs")
        cls.sha_v098 = commit(
            cls.legacy,
            {
                "Assets/Scripts/Combat.cs": "float ArmorMitigation(float a) => 640f / (640f + a);\n",
                "Assets/Scripts/SailingFormula.cs": (
                    "namespace Ravenfall.Sailing {\n"
                    "  public static class SailingRules {\n"
                    "    public static int SailingExp(int lvl) => lvl * 25;\n"
                    "  }\n"
                    "}\n"
                ),
                "Assets/Prefabs/Hero.prefab": "unity prefab noise\n",
            },
            message="Combat v2: armor as 640 / (640 + armor)",
            date="2026-12-06T12:00:00Z",
        )
        __ = git(cls.legacy, "tag", "-a", "v0.9.8.3a-alpha", "-m", "Release v0.9.8.3a")

        # Unreleased commit AFTER v0.9.8.3a on main, plus a future tag
        cls.sha_future = commit(
            cls.legacy,
            {"Assets/Scripts/Combat.cs": "float ArmorMitigation(float a) => 999f / (999f + a);\n"},
            message="unreleased future combat experiment",
            date="2026-12-10T12:00:00Z",
        )
        __ = git(cls.legacy, "tag", "v0.9.9.0-pre")

        # Detach HEAD at the released tag, matching SourceSyncer release_tag mode
        __ = git(cls.legacy, "checkout", "-q", "--detach", "refs/tags/v0.9.8.3a-alpha")

        # Tagless RavenNest repo
        cls.nest_old = make_repo(
            cls.nest,
            {"src/Exp.cs": "int DropRoll() => 100;\n"},
            message="old drop roll",
            date="2026-10-15T12:00:00Z",
        )
        cls.nest_new = commit(
            cls.nest,
            {"src/Exp.cs": "int DropRoll() => 250;\n"},
            message="buff drop roll for v0.9.8",
            date="2026-12-05T12:00:00Z",
        )

        # channelbot repo (must NOT get history access)
        __ = make_repo(
            cls.bot,
            {"docs/architecture.md": "# Arch\n", ".env": "SECRET=hunter2\n"},
            message="bot init",
            date="2026-11-01T12:00:00Z",
        )

    def setUp(self):
        self.sandbox = SourceSandbox.from_paths(
            ravenfall_legacy=self.legacy,
            ravennest=self.nest,
            channelbot=self.bot,
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_refs_lists_released_tags_and_hides_future_tags(self):
        res = self.sandbox.refs("ravenfall_legacy")
        names = [r["ref"] for r in res["refs"]]
        self.assertIn("v0.9.8.3a-alpha", names)
        self.assertIn("v0.9.6.2a-alpha", names)
        self.assertIn("v0.9.6.0a-alpha", names)
        self.assertNotIn("v0.9.9.0-pre", names, "tags ahead of HEAD must be excluded")
        self.assertEqual(res["head"]["ref"], "v0.9.8.3a-alpha")
        self.assertFalse(res["shallow"])

        filtered = self.sandbox.refs("ravenfall_legacy", query="0.9.6")
        self.assertEqual({r["ref"] for r in filtered["refs"]}, {"v0.9.6.0a-alpha", "v0.9.6.2a-alpha"})

        nest = self.sandbox.refs("ravennest")
        self.assertEqual(nest["refs"], [])
        self.assertIn("no release tags", nest["hint"].lower())

    def test_later_and_unreleased_commits_are_blocked(self):
        for bad_ref in (self.sha_future, self.sha_future[:8], "v0.9.9.0-pre", "main", "origin/main", "refs/remotes/origin/main"):
            with self.subTest(ref=bad_ref):
                with self.assertRaises(SandboxError):
                    self.sandbox.read("ravenfall_legacy", "Assets/Scripts/Combat.cs", ref=bad_ref)
                with self.assertRaises(SandboxError):
                    self.sandbox.diff("ravenfall_legacy", "v0.9.6.0a-alpha", bad_ref)

    def test_channelbot_docs_history_is_refused(self):
        with self.assertRaises(SandboxError):
            self.sandbox.refs("channelbot_docs")
        with self.assertRaises(SandboxError):
            self.sandbox.log("channelbot_docs")
        with self.assertRaises(SandboxError):
            self.sandbox.diff("channelbot_docs", "HEAD")
        with self.assertRaises(SandboxError):
            self.sandbox.read("channelbot_docs", "docs/architecture.md", ref="HEAD")
        with self.assertRaises(SandboxError):
            self.sandbox.glob("channelbot_docs", "**/*.md", ref="HEAD")
        with self.assertRaises(SandboxError):
            self.sandbox.grep("channelbot_docs", "Arch", ref="HEAD")

    def test_read_glob_grep_at_ref_do_not_mutate_working_tree(self):
        before_head = git(self.legacy, "rev-parse", "HEAD")
        before_text = (self.legacy / "Assets/Scripts/Combat.cs").read_text(encoding="utf-8")

        # Historical read of old release & side-branch hotfix
        _, old_text = self.sandbox.read("ravenfall_legacy", "Assets/Scripts/Combat.cs", ref="v0.9.6.0a-alpha")
        self.assertIn("ravenfall_legacy@v0.9.6.0a-alpha:Assets/Scripts/Combat.cs", old_text)
        self.assertIn("a / (a + 100f)", old_text)

        _, hotfix_text = self.sandbox.read("ravenfall_legacy", "Assets/Scripts/Combat.cs", ref="v0.9.6.2a-alpha")
        self.assertIn("a / (a + 120f)", hotfix_text)

        # Binary files at ref are refused
        with self.assertRaises(SandboxError):
            self.sandbox.read("ravenfall_legacy", "Assets/Sprites/icon.png", ref="v0.9.6.0a-alpha")

        # Glob at ref sees deleted/old-name files
        old_files = self.sandbox.glob("ravenfall_legacy", "**/*.cs", ref="v0.9.6.0a-alpha")
        self.assertIn("Assets/Scripts/OldOnly.cs", old_files)
        self.assertIn("Assets/Scripts/RenamedOld.cs", old_files)
        self.assertNotIn("Assets/Scripts/OldOnly.cs", self.sandbox.glob("ravenfall_legacy", "**/*.cs"))

        # Grep at ref finds deleted symbol and skips binary files
        found = self.sandbox.grep("ravenfall_legacy", r"OldConst\s*=", path_glob="Assets/Scripts/**/*.cs", ref="v0.9.6.0a-alpha")
        self.assertEqual(
            found["matches"],
            [{"path": "Assets/Scripts/OldOnly.cs", "line": 2, "text": "int OldConst = 42;"}],
        )
        self.assertFalse(found["truncated"])

        # Working tree & HEAD untouched
        self.assertEqual(git(self.legacy, "rev-parse", "HEAD"), before_head)
        self.assertEqual((self.legacy / "Assets/Scripts/Combat.cs").read_text(encoding="utf-8"), before_text)

    def test_log_filters_follow_dates_grep_and_pickaxe(self):
        # Single-file --follow tracks rename from RenamedOld.cs -> SailingFormula.cs
        followed = self.sandbox.log("ravenfall_legacy", path="Assets/Scripts/SailingFormula.cs")
        self.assertEqual(len(followed["commits"]), 2)

        # Date range on tagless ravennest
        before_nov = self.sandbox.log("ravennest", until="2026-11-01")
        self.assertEqual(len(before_nov["commits"]), 1)
        self.assertEqual(before_nov["commits"][0]["sha"], self.nest_old[:8])

        # Commit message grep
        msg_hit = self.sandbox.log("ravenfall_legacy", grep="Combat v2")
        self.assertEqual([c["sha"] for c in msg_hit["commits"]], [self.sha_v098[:8]])

        # Pickaxe (-S) finds commit that introduced 640f
        pickaxe = self.sandbox.log("ravenfall_legacy", search="640f")
        self.assertEqual([c["sha"] for c in pickaxe["commits"]], [self.sha_v098[:8]])

        # Ref range since_ref..ref
        ranged = self.sandbox.log("ravenfall_legacy", since_ref="v0.9.6.0a-alpha", ref="v0.9.8.3a-alpha")
        self.assertEqual([c["sha"] for c in ranged["commits"]], [self.sha_v098[:8]])

    def test_diff_stat_file_patch_pagination_and_single_commit(self):
        # Stat summary skips binary/Unity assets (.prefab)
        stat = self.sandbox.diff("ravenfall_legacy", "v0.9.6.0a-alpha", "v0.9.8.3a-alpha")
        paths = {f["path"] for f in stat["files"]}
        self.assertIn("Assets/Scripts/Combat.cs", paths)
        self.assertNotIn("Assets/Prefabs/Hero.prefab", paths)
        self.assertEqual(stat["binary_or_asset_files_skipped"], 1)

        # Per-file unified diff
        patch_res = self.sandbox.diff(
            "ravenfall_legacy", "v0.9.6.0a-alpha", "v0.9.8.3a-alpha", path="Assets/Scripts/Combat.cs",
        )
        self.assertIn("-float ArmorMitigation(float a) => a / (a + 100f);", patch_res["diff"])
        self.assertIn("+float ArmorMitigation(float a) => 640f / (640f + a);", patch_res["diff"])
        self.assertFalse(patch_res["truncated"])

        # Pagination on diff
        page1 = self.sandbox.diff(
            "ravenfall_legacy", "v0.9.6.0a-alpha", "v0.9.8.3a-alpha",
            path="Assets/Scripts/Combat.cs", start_line=1, end_line=3,
        )
        self.assertTrue(page1["truncated"])
        self.assertEqual(page1["next_start_line"], 4)

        # Single commit diff (including root commit)
        single = self.sandbox.diff("ravennest", commit=self.nest_new, path="src/Exp.cs")
        self.assertIn("-int DropRoll() => 100;", single["diff"])
        self.assertIn("+int DropRoll() => 250;", single["diff"])
        root_commit = self.sandbox.diff("ravennest", commit=self.nest_old, path="src/Exp.cs")
        self.assertIn("+int DropRoll() => 100;", root_commit["diff"])
        self.assertEqual(root_commit["from_ref"], "(root)")

        # Mutually exclusive validation
        with self.assertRaises(SandboxError):
            self.sandbox.diff("ravennest", from_ref="HEAD", commit=self.nest_new)
        with self.assertRaises(SandboxError):
            self.sandbox.diff("ravennest")

    def test_ref_date_and_option_injection_are_refused(self):
        for bad_ref in ("--upload-pack=evil", "-n", "v0.9.6..HEAD", "HEAD@{1}", "HEAD:file", "a b", ""):
            with self.subTest(bad_ref=bad_ref):
                with self.assertRaises(SandboxError):
                    self.sandbox.read("ravenfall_legacy", "Assets/Scripts/Combat.cs", ref=bad_ref)
        for bad_date in ("yesterday", "--exec=x", "2026-11-07; rm -rf /", "not-a-date"):
            with self.subTest(bad_date=bad_date):
                with self.assertRaises(SandboxError):
                    self.sandbox.log("ravennest", since=bad_date)
        with self.assertRaises(SandboxError):
            self.sandbox.log("ravennest", path="../secret")

    def test_session_separates_head_and_historical_reads(self):
        session = SourceSession(self.sandbox)
        __ = session.read("ravenfall_legacy", "Assets/Scripts/Combat.cs", ref="v0.9.6.0a-alpha")
        self.assertEqual(session.read_files, set())
        self.assertEqual(session.historical_reads, {f"ravenfall_legacy@{self.sha_v096[:8]}:Assets/Scripts/Combat.cs"})
        self.assertTrue(session.used_history)

        __ = session.read("ravenfall_legacy", "Assets/Scripts/Combat.cs")
        self.assertEqual(session.read_files, {"ravenfall_legacy:Assets/Scripts/Combat.cs"})


# Stands in for Git for Windows' `cmd\git.exe`: a launcher whose child holds the same pipes
# and keeps writing, so killing the launcher alone leaves them open.
_LAUNCHER = (
    "import subprocess, sys\n"
    "child = 'import sys\\nwhile True:\\n    sys.stdout.buffer.write(b\"x\" * 65536)\\n    sys.stdout.flush()\\n'\n"
    "subprocess.run([sys.executable, '-c', child])\n"
)


class GitProcessTests(unittest.TestCase):
    def test_git_executable_is_the_real_binary(self):
        from bot.ai_help import sandbox

        exe = sandbox._git_executable()
        self.assertNotIn(os.path.join("Git", "cmd"), exe)
        done = sandbox.subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20)
        self.assertEqual(done.returncode, 0)
        self.assertIn("git version", done.stdout)

    def test_capped_output_returns_when_a_child_holds_the_pipes(self):
        from bot.ai_help import sandbox

        with tempfile.TemporaryDirectory() as tmp:
            root = sandbox.SourceRoot("ravennest", Path(tmp))
            box = SourceSandbox({})
            result: dict[str, object] = {}

            def run() -> None:
                result["out"] = box._git_stream_bytes(root, max_bytes=1000, timeout=60)

            with patch.object(sandbox, "_git_base", lambda: (sys.executable, "-c", _LAUNCHER)):
                thread = threading.Thread(target=run, daemon=True)
                thread.start()
                thread.join(15)
            self.assertFalse(thread.is_alive(), "reading git's output hung after the kill")
            out, capped, _rc, _err = result["out"]
            self.assertTrue(capped)
            self.assertEqual(len(out), 1000)


class AskDeadlineTests(AsyncTestCase):
    async def test_extend_deadline_only_pushes_it_later(self):
        # Mirrors AiHelpService._extend_deadline: never shortens the timeout
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(10) as cm:
            first = cm.when()

            def extend(seconds):
                target = loop.time() + seconds
                if cm.when() is not None and cm.when() < target:
                    cm.reschedule(target)

            extend(1)
            self.assertEqual(cm.when(), first)
            extend(100)
            self.assertGreater(cm.when(), first + 80)


if __name__ == "__main__":
    unittest.main()
