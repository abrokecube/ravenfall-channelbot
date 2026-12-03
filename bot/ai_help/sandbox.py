"""Read-only source tools for the Code Researcher, and a safe math evaluator.

Every path is resolved with `Path.resolve()` and must stay inside its repo's root,
so `..` and symlinks that point outside are refused. `channelbot_docs` is this repo,
limited to an allowlist (`docs/`, `bot/cogs/`, `bot/gamecommands/`, two data files);
secrets such as `.env`, `channels.json` and `data.db` are refused everywhere.

`safe_eval()` walks the expression's AST itself: numbers, arithmetic, comparisons,
lists, comprehensions, a few builtins and `math.*`. No names, attributes, imports,
strings or calls outside that list, and caps on sizes and work.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import math
import operator
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator

from bot.ai_help.client import ToolError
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


# Safe math


class MathError(ToolError):
    """The expression isn't allowed or is too expensive."""


MAX_EXPR_CHARS = 2000
MAX_SEQUENCE = 100_000
MAX_INT_BITS = 100_000
MAX_OPS = 1_000_000

_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type, Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Not: operator.not_,
}
_COMPARE_OPS: dict[type, Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}
_CONSTANTS = {"pi": math.pi, "e": math.e, "tau": math.tau, "inf": math.inf, "True": True, "False": False}
_MATH_FUNCS = frozenset({
    "floor", "ceil", "sqrt", "isqrt", "log", "log2", "log10", "exp", "sin", "cos", "tan",
    "asin", "acos", "atan", "atan2", "fabs", "trunc", "hypot", "fsum", "prod", "gcd", "lcm",
    "comb", "perm", "factorial", "pow", "degrees", "radians", "copysign", "fmod", "isclose",
})


def _number(value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MathError("Arithmetic only works on numbers")
    return value


def _check_size(value: Any) -> Any:
    if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > MAX_INT_BITS:
        raise MathError("Number too large")
    if isinstance(value, list) and len(value) > MAX_SEQUENCE:
        raise MathError("List too long")
    return value


def _safe_range(*args: Any) -> list[int]:
    if not 1 <= len(args) <= 3 or not all(isinstance(a, int) and not isinstance(a, bool) for a in args):
        raise MathError("range() takes 1-3 integers")
    r = range(*args)
    if len(r) > MAX_SEQUENCE:
        raise MathError("range too long")
    return list(r)


def _seq(value: Any) -> list[Any]:
    if not isinstance(value, (list, tuple)):
        raise MathError("Expected a list")
    return list(value)


_FUNCS: dict[str, Callable[..., Any]] = {
    "abs": lambda x: abs(_number(x)),
    "round": lambda x, n=0: round(_number(x), int(n)) if n else round(_number(x)),
    "min": lambda *a: min(_seq(a[0]) if len(a) == 1 else a),
    "max": lambda *a: max(_seq(a[0]) if len(a) == 1 else a),
    "sum": lambda xs, start=0: sum(_seq(xs), start),
    "len": lambda xs: len(_seq(xs)),
    "int": lambda x: int(_number(x)),
    "float": lambda x: float(_number(x)),
    "sorted": lambda xs: sorted(_seq(xs)),
    "list": lambda xs: _seq(xs),
    "range": _safe_range,
}


class _Evaluator:
    def __init__(self):
        self.ops = 0
        self.scopes: list[dict[str, Any]] = []

    def tick(self) -> None:
        self.ops += 1
        if self.ops > MAX_OPS:
            raise MathError("Expression does too much work")

    def lookup(self, name: str) -> Any:
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        if name in _CONSTANTS:
            return _CONSTANTS[name]
        raise MathError(f"Unknown name {name!r}")

    def eval(self, node: ast.AST) -> Any:
        self.tick()
        match node:
            case ast.Constant(value=value):
                if isinstance(value, (int, float)) and not isinstance(value, complex):
                    return value
                raise MathError("Only numbers are allowed")
            case ast.Name(id=name):
                return self.lookup(name)
            case ast.Attribute(value=ast.Name(id="math"), attr=attr) if attr in ("pi", "e", "tau", "inf"):
                return _CONSTANTS[attr]
            case ast.BinOp(left=left, op=op, right=right):
                fn = _BIN_OPS.get(type(op))
                if fn is None:
                    raise MathError(f"Operator {type(op).__name__} is not allowed")
                a, b = _number(self.eval(left)), _number(self.eval(right))
                if isinstance(op, ast.Pow) and isinstance(a, int) and isinstance(b, int):
                    if b < 0:
                        return float(a) ** b
                    if abs(a) > 1 and b * math.log2(abs(a)) > MAX_INT_BITS:
                        raise MathError("Number too large")
                if isinstance(op, ast.Mult) and isinstance(a, int) and isinstance(b, int):
                    if a.bit_length() + b.bit_length() > MAX_INT_BITS:
                        raise MathError("Number too large")
                try:
                    return _check_size(fn(a, b))
                except (ZeroDivisionError, OverflowError, ValueError) as e:
                    raise MathError(f"{type(e).__name__}: {e}") from e
            case ast.UnaryOp(op=op, operand=operand):
                fn = _UNARY_OPS.get(type(op))
                if fn is None:
                    raise MathError("Operator not allowed")
                value = self.eval(operand)
                return fn(value) if isinstance(op, ast.Not) else fn(_number(value))
            case ast.BoolOp(op=op, values=values):
                result: Any = None
                for v in values:
                    result = self.eval(v)
                    if isinstance(op, ast.And) and not result:
                        return result
                    if isinstance(op, ast.Or) and result:
                        return result
                return result
            case ast.Compare(left=left, ops=ops, comparators=comparators):
                a = self.eval(left)
                for op, comp in zip(ops, comparators):
                    fn = _COMPARE_OPS.get(type(op))
                    if fn is None:
                        raise MathError("Comparison not allowed")
                    b = self.eval(comp)
                    if not fn(a, b):
                        return False
                    a = b
                return True
            case ast.IfExp(test=test, body=body, orelse=orelse):
                return self.eval(body) if self.eval(test) else self.eval(orelse)
            case ast.List(elts=elts) | ast.Tuple(elts=elts):
                if len(elts) > MAX_SEQUENCE:
                    raise MathError("List too long")
                return [self.eval(e) for e in elts]
            case ast.Subscript(value=value, slice=index):
                seq = _seq(self.eval(value))
                if isinstance(index, ast.Slice):
                    parts = [self.eval(p) if p is not None else None for p in (index.lower, index.upper, index.step)]
                    if not all(p is None or (isinstance(p, int) and not isinstance(p, bool)) for p in parts):
                        raise MathError("Slice bounds must be integers")
                    return seq[slice(*parts)]
                i = self.eval(index)
                if not isinstance(i, int) or isinstance(i, bool):
                    raise MathError("Index must be an integer")
                try:
                    return seq[i]
                except IndexError as e:
                    raise MathError("Index out of range") from e
            case ast.ListComp(elt=elt, generators=gens) | ast.GeneratorExp(elt=elt, generators=gens):
                out: list[Any] = []
                self._comprehension(elt, list(gens), out)
                return out
            case ast.Call(func=func, args=args, keywords=keywords):
                if keywords:
                    raise MathError("Keyword arguments are not allowed")
                if any(isinstance(a, ast.Starred) for a in args):
                    raise MathError("*args is not allowed")
                fn = self._function(func)
                values = [self.eval(a) for a in args]
                try:
                    if fn is math.factorial and values and isinstance(values[0], int) and values[0] > 1000:
                        raise MathError("factorial argument too large")
                    if fn in (math.comb, math.perm) and any(isinstance(v, int) and v > 100_000 for v in values):
                        raise MathError("comb/perm arguments too large")
                    return _check_size(fn(*values))
                except MathError:
                    raise
                except (TypeError, ValueError, OverflowError, ZeroDivisionError) as e:
                    raise MathError(f"{type(e).__name__}: {e}") from e
            case _:
                raise MathError(f"{type(node).__name__} is not allowed")

    def _function(self, func: ast.AST) -> Callable[..., Any]:
        match func:
            case ast.Name(id=name) if name in _FUNCS:
                return _FUNCS[name]
            case ast.Attribute(value=ast.Name(id="math"), attr=attr) if attr in _MATH_FUNCS:
                return getattr(math, attr)
            case ast.Name(id=name) if name in _MATH_FUNCS:
                return getattr(math, name)
        raise MathError("Only basic functions and math.* are allowed")

    def _comprehension(self, elt: ast.AST, gens: list[ast.comprehension], out: list[Any]) -> None:
        if not gens:
            out.append(self.eval(elt))
            if len(out) > MAX_SEQUENCE:
                raise MathError("List too long")
            return
        gen, rest = gens[0], gens[1:]
        if not isinstance(gen.target, ast.Name) or gen.is_async:
            raise MathError("Comprehensions need a simple loop variable")
        for item in _seq(self.eval(gen.iter)):
            self.tick()
            self.scopes.append({gen.target.id: item})
            try:
                if all(self.eval(cond) for cond in gen.ifs):
                    self._comprehension(elt, rest, out)
            finally:
                self.scopes.pop()


def safe_eval(expression: str) -> Any:
    """Evaluates a math expression without running any Python code.

    Args:
        expression: e.g. `sum(math.floor(l / 10) * 100 for l in range(1, 51))`.

    Returns:
        The value.

    Raises:
        MathError: The expression uses something not allowed or is too expensive.
    """
    if not isinstance(expression, str) or not expression.strip():
        raise MathError("Empty expression")
    if len(expression) > MAX_EXPR_CHARS:
        raise MathError("Expression too long")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except SyntaxError as e:
        raise MathError(f"Syntax error: {e.msg}") from e
    return _Evaluator().eval(tree.body)


def make_eval_math_tool() -> Tool:
    """Build the `eval_math` tool shared by the orchestrator, researcher and data agents.

    It is the closest thing to a script tool any agent gets, and it still runs no
    Python: `safe_eval()` interprets the AST itself.

    Returns:
        A `Tool` named `"eval_math"` taking one `expression` string.
    """
    async def eval_math(expression: str) -> Any:
        return {"result": repr(safe_eval(expression))}

    return Tool(
        "eval_math",
        "Evaluate a math expression safely (arithmetic, math.*, sum/min/max, comprehensions over range).",
        {"type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]},
        eval_math,
    )
