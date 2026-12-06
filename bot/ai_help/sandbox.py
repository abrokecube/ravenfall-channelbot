"""Read-only source tools for the Code Researcher, and the `compute` tool.

Every path is resolved with `Path.resolve()` and must stay inside its repo's root,
so `..` and symlinks that point outside are refused. `channelbot_docs` is this repo,
limited to an allowlist (`docs/`, `bot/cogs/`, `bot/gamecommands/`, two data files);
secrets such as `.env`, `channels.json` and `data.db` are refused everywhere.

`make_compute_tool()` builds the `compute` tool on `scripting/` (a Python-like script
interpreter that runs no Python, in worker processes); `safe_eval()` runs a script in
this process.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from bot.ai_help.client import TOOL_RESULTS, ToolError
from bot.ai_help.scripting import lang
from bot.ai_help.scripting.pool import ComputeError, ComputePool, game_data, get_pool
from bot.ai_help.types import Tool

REPO_NAMES = ("ravenfall_legacy", "ravennest", "ravenbot", "channelbot_docs")
CHANNELBOT_DOCS_ALLOW = (
    "docs/",
    "bot/cogs/",
    "bot/gamecommands/",
    "data/definitions.yaml",
    "data/item_values.json",
)
DENIED_NAMES = frozenset({
    ".git", ".env", "channels.json", "user_token.json", "data.db", "logs", ".venv", "pid",
})
SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", "bin", "obj", "Library", "Temp"})
BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".dll", ".exe", ".pdb", ".zip", ".7z", ".bin",
    ".db", ".so", ".dylib", ".mp3", ".wav", ".ogg", ".fbx", ".asset", ".unity", ".prefab",
    ".mat", ".anim", ".controller", ".ttf", ".otf", ".psd", ".tga", ".meta",
})
MAX_READ_LINES = 200
MAX_READ_CHARS = 16_000
MAX_GREP_FILE_BYTES = 2 * 1024 * 1024
MAX_WALK_FILES = 200_000
MAX_LINE_CHARS = 240
GREP_TIMEOUT_SECONDS = 20
_GREP_WORKER = Path(__file__).with_name("grep_worker.py")

# Inline flags such as "(?i)" at the start of a pattern
_LEADING_FLAGS = re.compile(r"^\(\?[aiLmsux]+\)")


class SandboxError(ToolError):
    """A path or pattern was refused."""


def trim_wildcards(pattern: str) -> str:
    """Drops a leading `^.*` and a trailing `.*$`, which change nothing for a search within lines.

    On a long line they make the search quadratic: `.*thorn.*` over RavenNest's
    one-line JSON files took minutes where `thorn` takes milliseconds.
    """
    flags_match = _LEADING_FLAGS.match(pattern)
    flags = flags_match.group(0) if flags_match else ""
    body = pattern[len(flags):]
    if "|" in body:
        # `.*a|b` ends the first branch, not the whole pattern; leave alternations alone
        return pattern
    while body.startswith(("^.*", ".*")):
        body = body[3:] if body.startswith("^") else body[2:]
        body = body.lstrip("?")
    while body.endswith(".*") or body.endswith(".*$"):
        cut = body[:-3] if body.endswith("$") else body[:-2]
        escapes = len(cut) - len(cut.rstrip("\\"))
        if escapes % 2:
            break  # `\.*` is a run of literal dots
        body = cut
    if not body:
        return pattern
    return flags + body


@dataclass(frozen=True)
class SourceRoot:
    """One readable repo.

    Attributes:
        name: Its tool name, e.g. "ravennest".
        path: Its folder.
        allow: If set, only these relative paths (folders end in "/") may be read.
    """

    name: str
    path: Path
    allow: tuple[str, ...] | None = None


@dataclass(frozen=True)
class GrepMatch:
    path: str
    line: int
    text: str


def _normalize_rel(path: str) -> str:
    rel = str(path).replace("\\", "/").strip()
    if not rel or rel.startswith("/") or re.match(r"^[a-zA-Z]:", rel) or rel.startswith("~"):
        raise SandboxError(f"Use a path relative to the repo root, not {path!r}")
    if ".." in rel.split("/"):
        raise SandboxError("'..' is not allowed in paths")
    return rel


def _is_allowed(root: SourceRoot, rel: str) -> bool:
    parts = rel.split("/")
    if any(part in DENIED_NAMES for part in parts):
        return False
    if root.allow is None:
        return True
    return any(rel == a or (a.endswith("/") and rel.startswith(a)) for a in root.allow)


def _matches(rel: str, pattern: str) -> bool:
    if "/" not in pattern:
        return fnmatch.fnmatch(rel.rsplit("/", 1)[-1], pattern)
    return PurePosixPath(rel).full_match(pattern)


class SourceSandbox:
    """Read-only access to the game sources and this repo's allowlisted docs.

    Args:
        roots: The readable repos by name. Repos whose folder is missing are skipped.
    """

    def __init__(self, roots: dict[str, SourceRoot]):
        self.roots = {name: SourceRoot(r.name, Path(r.path).resolve(), r.allow) for name, r in roots.items()}

    @classmethod
    def from_paths(
        cls,
        *,
        ravenfall_legacy: str | Path | None = None,
        ravennest: str | Path | None = None,
        ravenbot: str | Path | None = None,
        channelbot: str | Path | None = None,
    ) -> SourceSandbox:
        """Builds the sandbox from folders; empty ones are left out."""
        roots: dict[str, SourceRoot] = {}
        for name, path in (("ravenfall_legacy", ravenfall_legacy), ("ravennest", ravennest), ("ravenbot", ravenbot)):
            if path:
                roots[name] = SourceRoot(name, Path(path))
        if channelbot:
            roots["channelbot_docs"] = SourceRoot("channelbot_docs", Path(channelbot), CHANNELBOT_DOCS_ALLOW)
        return cls(roots)

    def available(self) -> list[str]:
        """The repos that exist on disk."""
        return [name for name, root in self.roots.items() if root.path.is_dir()]

    def _root(self, repo: str) -> SourceRoot:
        root = self.roots.get(repo)
        if root is None or not root.path.is_dir():
            raise SandboxError(f"Unknown or unavailable repo {repo!r}. Available: {', '.join(self.available())}")
        return root

    def resolve(self, repo: str, path: str) -> tuple[SourceRoot, Path, str]:
        """Checks a path and returns (root, absolute path, path relative to the root).

        Raises:
            SandboxError: The path leaves the root, follows a symlink out, or isn't allowlisted.
        """
        root = self._root(repo)
        rel = _normalize_rel(path)
        target = (root.path / rel).resolve()
        if not target.is_relative_to(root.path):
            raise SandboxError(f"{path!r} is outside {repo}")
        rel = target.relative_to(root.path).as_posix()
        if not _is_allowed(root, rel):
            raise SandboxError(f"{path!r} is not readable in {repo}")
        return root, target, rel

    def _walk(self, root: SourceRoot) -> Iterator[tuple[str, Path]]:
        starts = [root.path / a.rstrip("/") for a in root.allow] if root.allow else [root.path]
        seen = 0
        for start in starts:
            if start.is_file():
                candidates: Iterator[tuple[str, list[str], list[str]]] = iter([(str(start.parent), [], [start.name])])
            elif start.is_dir():
                candidates = os.walk(start, followlinks=False)
            else:
                continue
            for dirpath, dirnames, filenames in candidates:
                dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and d not in DENIED_NAMES)
                for name in sorted(filenames):
                    full = Path(dirpath) / name
                    try:
                        resolved = full.resolve()
                    except OSError:
                        continue
                    if not resolved.is_relative_to(root.path):
                        continue
                    rel = full.relative_to(root.path).as_posix()
                    if not _is_allowed(root, rel):
                        continue
                    seen += 1
                    if seen > MAX_WALK_FILES:
                        return
                    yield rel, resolved

    def glob(self, repo: str, pattern: str, limit: int = 50) -> list[str]:
        """Files whose path matches a glob such as `**/*Dungeon*.cs`."""
        root = self._root(repo)
        pattern = _normalize_rel(pattern)
        limit = max(1, min(int(limit), 200))
        return [rel for rel, _ in self._walk(root) if _matches(rel, pattern)][:limit]

    def grep(self, repo: str, pattern: str, path_glob: str | None = None, limit: int = 30) -> dict[str, Any]:
        """Lines matching a regex (or the literal text if it isn't a valid regex).

        The search runs in a child process (see `grep_worker.py`) and is killed
        after `GREP_TIMEOUT_SECONDS`.
        """
        root = self._root(repo)
        if not pattern or len(pattern) > 300:
            raise SandboxError("Pattern must be 1-300 characters")
        pattern = trim_wildcards(pattern)
        try:
            re.compile(pattern)
        except re.error:
            pattern = re.escape(pattern)
        glob_pattern = _normalize_rel(path_glob) if path_glob else None
        limit = max(1, min(int(limit), 100))
        files = [
            [rel, str(full)] for rel, full in self._walk(root)
            if not (glob_pattern and not _matches(rel, glob_pattern)) and full.suffix.lower() not in BINARY_SUFFIXES
        ]
        job = {
            "pattern": pattern,
            "files": files,
            "limit": limit,
            "max_file_bytes": MAX_GREP_FILE_BYTES,
            "max_line_chars": MAX_LINE_CHARS,
            "binary_suffixes": sorted(BINARY_SUFFIXES),
        }
        try:
            done = subprocess.run(
                [sys.executable, "-I", str(_GREP_WORKER)],
                input=json.dumps(job).encode("utf-8"),
                capture_output=True,
                timeout=GREP_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            raise SandboxError(
                f"The search took over {GREP_TIMEOUT_SECONDS} seconds and was stopped. Use a simpler pattern, "
                "without '.*' around words, or narrow it with path_glob"
            ) from None
        if done.returncode != 0:
            raise SandboxError(f"The search failed: {done.stderr.decode('utf-8', errors='replace').strip()[-300:]}")
        result = json.loads(done.stdout.decode("utf-8"))
        matches = [GrepMatch(path, line, text) for path, line, text in result["matches"]]
        return {
            "matches": [{"path": m.path, "line": m.line, "text": m.text} for m in matches],
            "truncated": result["truncated"],
        }

    def read(self, repo: str, path: str, start_line: int = 1, end_line: int = MAX_READ_LINES) -> tuple[str, str]:
        """Numbered lines from a file, at most 200 lines / 16 KB. Returns (relative path, text)."""
        _root, target, rel = self.resolve(repo, path)
        if not target.is_file():
            raise SandboxError(f"No such file {path!r} in {repo}")
        if target.suffix.lower() in BINARY_SUFFIXES:
            raise SandboxError("Binary files can't be read")
        start = max(1, int(start_line))
        end = max(start, min(int(end_line), start + MAX_READ_LINES - 1))
        out: list[str] = []
        size = 0
        total = 0
        with target.open("r", encoding="utf-8", errors="replace") as f:
            for number, line in enumerate(f, 1):
                total = number
                if number < start:
                    continue
                if number > end:
                    continue
                text = f"{number}: {line.rstrip()}"
                if size + len(text) > MAX_READ_CHARS:
                    out.append("… (output cap reached)")
                    end = number - 1
                    break
                out.append(text)
                size += len(text) + 1
        header = f"{repo}:{rel} lines {start}-{min(end, total)} of {total}"
        return rel, header + "\n" + "\n".join(out)


@dataclass
class SourceSession:
    """A researcher job's view of the sandbox; it remembers which files were read.

    Sources cited in KB notes must be among `read_files` (as `repo:path`).
    """

    sandbox: SourceSandbox
    read_files: set[str] = field(default_factory=set)

    def glob(self, repo: str, pattern: str, limit: int = 50) -> list[str]:
        return self.sandbox.glob(repo, pattern, limit)

    def grep(self, repo: str, pattern: str, path_glob: str | None = None, limit: int = 30) -> dict[str, Any]:
        return self.sandbox.grep(repo, pattern, path_glob, limit)

    def read(self, repo: str, path: str, start_line: int = 1, end_line: int = MAX_READ_LINES) -> str:
        rel, text = self.sandbox.read(repo, path, start_line, end_line)
        self.read_files.add(f"{repo}:{rel}")
        return text


# Compute


class MathError(ToolError):
    """The script isn't allowed, failed, or went over a limit."""


_RESULT_REF = re.compile(r"\br[1-9][0-9]{0,5}\b")
_GAME_DATA_LOADED = False


def _ensure_game_data() -> None:
    global _GAME_DATA_LOADED
    if not _GAME_DATA_LOADED:
        data = game_data()
        lang.set_game_data(data.get("exp_for_level"), data.get("item_values"))
        _GAME_DATA_LOADED = True


def safe_eval(expression: str, results: dict[str, Any] | None = None) -> Any:
    """Runs a `compute` script in this process, with the in-process limits (`lang.LIMITS`).

    The bot's agents run scripts in worker processes (`make_compute_tool`); this is for
    tests and quick checks.

    Returns:
        The last expression's value, or a dict of the assigned variables when the
        script doesn't end with an expression.

    Raises:
        MathError: The script uses something not allowed, failed, or is too expensive.
    """
    _ensure_game_data()
    try:
        return lang.run_script(expression, results).value
    except lang.ScriptError as e:
        raise MathError(str(e)) from None


_COMPUTE_BASE = (
    "Run a Python-like script and get its result. Use it for all math, counting, sorting, dates "
    "and random picks (never pick or calculate in your head). It runs in a sandbox for up to "
    "{timeout} seconds, so simulations and brute-force searches are fine.\n"
    "Write normal Python: statements on new lines or separated by ';', if/elif/else, for/while "
    "with break/continue, def/return, lambda, try/except/else/finally, raise, +=, tuple "
    "unpacking, comprehensions, f-strings with simple specs (f'{{x:,}}', f'{{x:.1f}}', "
    "f'{{x:>8}}', f'{{p:.1%}}'), print(). The result is the last line's value (or every variable "
    "if the last line is a statement) plus anything printed.\n"
    "Values: numbers, strings, True/False/None, lists, dicts (tuples and sets become lists). No "
    "class, with, global, yield, other modules, or attributes besides those listed.\n"
    "Builtins: abs round min max sum len int float str bool list tuple dict set sorted reversed "
    "range zip enumerate any all filter map divmod pow chr ord isinstance next print repr type; "
    "table(rows, headers=) makes a Markdown table from lists or dicts. "
    "sorted/min/max take key= and reverse=/default=.\n"
    "Methods: str lower upper title capitalize strip lstrip rstrip split rsplit splitlines join "
    "replace startswith endswith count find isdigit isalpha isalnum ljust rjust center zfill "
    "format ({{}}, {{0}}, {{name}} fields); list index count append extend insert pop remove "
    "sort(key=, reverse=) reverse copy; dict get keys values items pop setdefault update copy "
    "most_common(n). No % formatting.\n"
    "Modules (import is optional): math.*; random: random uniform randint randrange choice "
    "choices(xs, weights, k=) sample(xs, k) shuffle(xs) (returns a copy) seed(n) (each run is "
    "seeded; the output gives the seed when random was used); statistics: mean fmean "
    "median mode stdev pstdev variance pvariance quantiles(xs, n=); itertools: accumulate "
    "combinations permutations product(repeat=) chain pairwise; time: now() (unix seconds), "
    "parse(iso) -> seconds, iso(seconds), since(t), until(t), duration(seconds) -> '3h 12m', "
    "weekday(t), day_start(t) (UTC); collections: Counter(xs) (a dict of counts, most common "
    "first); re: search match fullmatch findall finditer split sub escape, flags= re.I re.M re.S "
    "(a match is a dict m[0], m[1], m['name'] with .group() .groups() .start() .span()); json: "
    "dumps(x, indent=) loads(s); bisect: bisect_left bisect_right insort (key=); functools: "
    "reduce; copy: copy deepcopy; "
    "game: exp_for_level(n) (exp from level n-1 to n), exp_between(a, b) (exp from the start of "
    "level a to level b), exp_to_next(n) (exp from level n to n+1), level_for_exp(exp, start=1) "
    "(highest level reached from the start of level start), item_value(name) (credit value or "
    "None), max_level.\n"
    "Examples:\n"
    "- random.choice(['ana', 'bob', 'cy'])\n"
    "- price = 1200; qty = 7; f'{{qty}} x {{price:,}} = {{price * qty:,}}'\n"
    "- next(lvl for lvl in range(51, game.max_level + 1) if game.exp_between(50, lvl) > 5_000_000)\n"
)
_COMPUTE_RESULTS = (
    "- sorted(r2['players'], key=lambda p: p['level'], reverse=True)[:5]\n"
    "- counts = {{}}\n  for p in r2['players']:\n      counts[p['skill']] = counts.get(p['skill'], 0) + 1\n  counts\n"
    "Earlier JSON tool results are named [r1], [r2], ... in their output; use them in a "
    "script by name (r2['players']) instead of copying numbers. Only your own results are visible.\n"
)
_COMPUTE_PLAIN = (
    "- players = [{{'name': 'ana', 'level': 9}}, {{'name': 'bob', 'level': 30}}]; "
    "sorted(players, key=lambda p: p['level'], reverse=True)[:5]\n"
)
MAX_OUTPUT_CHARS = lang.MAX_OUTPUT_CHARS


def _configured_timeout() -> float:
    try:
        from bot.config import get_settings

        return float(get_settings().ai_help_compute_timeout_seconds)
    except Exception:
        return 60.0


def make_compute_tool(
    *, results: bool = False, pool: ComputePool | None = None, max_output: int | None = None,
) -> Tool:
    """Build the `compute` tool shared by the orchestrator, researcher and data agents.

    It is the closest thing to a script tool any agent gets, and it still runs no Python:
    `scripting/lang.py` interprets the AST itself, in a worker process from
    `scripting/pool.py`, so a long script never blocks the bot.

    Args:
        results: Whether the calling agent's loop names its tool results (`r1`, ...), so
            the description may mention them and scripts may read them.
        pool: The worker pool; `get_pool()` when omitted.
        max_output: Where the result and printed text are cut, in characters;
            `MAX_OUTPUT_CHARS` when omitted.

    Returns:
        A `Tool` named `"compute"` taking one `expression` string. The agent loops still
        accept calls to its old name, `eval_math`.
    """
    async def compute(expression: str) -> Any:
        runner = pool or get_pool()
        named: dict[str, Any] | None = None
        if results:
            store = TOOL_RESULTS.get() or {}
            named = {name: store[name] for name in set(_RESULT_REF.findall(str(expression))) if name in store}
        try:
            if max_output is None:
                return await runner.run(expression, named or None)
            return await runner.run(expression, named or None, max_output=max_output)
        except ComputeError as e:
            raise MathError(str(e)) from None

    timeout = pool.timeout if pool is not None else _configured_timeout()
    description = (
        _COMPUTE_BASE.format(timeout=f"{timeout:g}")
        + (_COMPUTE_RESULTS if results else _COMPUTE_PLAIN).format()
        + f"Output is cut at {max_output or MAX_OUTPUT_CHARS} characters."
    )
    return Tool(
        "compute",
        description,
        {"type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]},
        compute,
    )
