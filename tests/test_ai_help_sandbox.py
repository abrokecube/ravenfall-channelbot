"""Run with: python -m unittest tests.test_ai_help_sandbox

The Code Researcher's read-only source sandbox (path traversal, symlink escapes,
size caps, the channelbot_docs allowlist) and the safe math evaluator.
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from bot.ai_help.sandbox import (
    MAX_READ_LINES,
    MathError,
    SandboxError,
    SourceSandbox,
    SourceSession,
    safe_eval,
    trim_wildcards,
)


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
        self.assertLess(len(text), 17_000)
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

    def test_dangerous_things_are_refused(self):
        for expr in (
            "__import__('os').system('echo hi')",
            "().__class__.__bases__[0].__subclasses__()",
            "open('x')",
            "eval('1')",
            "'abc' * 3",
            "lambda: 1",
            "math.__dict__",
            "x",
            "(y := 3)",
            "[1] * 10",
            "print(1)",
            "sum(range(3), start=1)",
            "{1: 2}",
            "f'{1}'",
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


if __name__ == "__main__":
    unittest.main()
