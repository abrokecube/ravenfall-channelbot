"""Read-only source tools for the Code Researcher, and the `compute` tool.

Every path is resolved with `Path.resolve()` and must stay inside its repo's root,
so `..` and symlinks that point outside are refused. `channelbot_docs` is this repo,
limited to an allowlist (`docs/`, `bot/cogs/`, `bot/gamecommands/`, two data files);
secrets such as `.env`, `channels.json` and `data.db` are refused everywhere.

Game code repos (`ravenfall_legacy`, `ravennest`, `ravenbot`) also expose read-only
git history (`refs`, `log`, `diff`, and `ref=` on `read`/`glob`/`grep`) directly from
the object store without ever touching the working tree, blocking commits ahead of
the checked-out release `HEAD`.

`make_compute_tool()` builds the `compute` tool on `scripting/` (a Python-like script
interpreter that runs no Python, in worker processes); `safe_eval()` runs a script in
this process.
"""

from __future__ import annotations

import fnmatch
import functools
import json
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator

from bot.ai_help.client import TOOL_RESULTS, ToolError
from bot.ai_help.scripting import lang
from bot.ai_help.scripting.pool import ComputeError, ComputePool, game_data, get_pool
from bot.ai_help.types import Tool

REPO_NAMES = ("ravenfall_legacy", "ravennest", "ravenbot", "channelbot_docs")
HISTORY_REPO_NAMES = ("ravenfall_legacy", "ravennest", "ravenbot")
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
GIT_TIMEOUT_SECONDS = 20
MAX_REFS_LIMIT = 100
MAX_LOG_LIMIT = 50
MAX_LOG_BODY_CHARS = 500
MAX_LOG_FILES_PER_COMMIT = 20
MAX_DIFF_LINES = 250
MAX_DIFF_CHARS = 16_000
MAX_DIFF_FILES = 100
MAX_HISTORY_BLOB_BYTES = 2 * 1024 * 1024
MAX_GIT_STDOUT_BYTES = 2 * 1024 * 1024
_EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_GIT_OPTIONS = (
    "--no-pager",
    "--no-optional-locks",
    "-c", "core.quotepath=false",
    "-c", "color.ui=false",
    "-c", "gc.auto=0",
    "-c", "diff.external=",
)


@functools.cache
def _git_executable() -> str:
    """The git binary itself, not the launcher that `git` on PATH may be.

    Git for Windows puts `cmd\\git.exe` on PATH, a launcher that runs the real git as
    a child. Killing the launcher leaves that child running with our pipes open, so a
    timeout never stops it, and a read after the kill blocks until it exits. When we
    stop reading early, the child blocks writing its output, so it never exits.
    `git --exec-path` names the directory that holds the real binary.
    """
    try:
        done = subprocess.run(
            ["git", "--exec-path"], capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return "git"
    exec_dir = Path(done.stdout.strip())
    if done.returncode == 0 and exec_dir.is_dir():
        for name in ("git.exe", "git"):
            candidate = exec_dir / name
            if candidate.is_file():
                return str(candidate)
    return "git"


def _git_base() -> tuple[str, ...]:
    return (_git_executable(), *_GIT_OPTIONS)
_REF_RE = re.compile(r"^[A-Za-z0-9._/~^][A-Za-z0-9._/~^-]{0,127}$")
_DISALLOWED_REF_PREFIXES = ("origin/", "refs/remotes/", "refs/stash")
_ISO_DATE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?$",
)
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


def _validate_ref(ref: str) -> str:
    """Validates a git ref (tag, SHA, HEAD, or HEAD~N) and rejects option/remote tricks.

    Args:
        ref: Raw ref string from a tool call.

    Returns:
        The stripped, validated ref string.

    Raises:
        SandboxError: The ref is malformed, looks like a git option, or names a remote/stash ref.
    """
    clean = str(ref or "").strip()
    if not clean or not _REF_RE.match(clean):
        raise SandboxError(f"Invalid git ref {ref!r}")
    if ".." in clean or "@{" in clean or clean.endswith("/") or "//" in clean:
        raise SandboxError(f"Invalid git ref {ref!r}")
    lowered = clean.lower()
    if any(lowered.startswith(prefix) for prefix in _DISALLOWED_REF_PREFIXES):
        raise SandboxError(f"Ref {ref!r} is not allowed; use HEAD, a release tag, or a commit SHA")
    return clean


def _validate_iso_date(value: str, *, end_of_day: bool = False) -> str:
    """Validates an ISO date/datetime string for `git log --since/--until`.

    Args:
        value: Date string like `'2026-11-07'` or `'2026-11-07T12:00:00Z'`.
        end_of_day: When True and `value` is date-only, append `T23:59:59Z` so the date is inclusive.

    Returns:
        Normalized ISO timestamp string.

    Raises:
        SandboxError: The value is not a valid ISO date.
    """
    clean = str(value or "").strip()
    if not _ISO_DATE_RE.match(clean):
        raise SandboxError(f"Invalid date {value!r}; use an ISO date like '2026-11-07'")
    if len(clean) == 10:
        return f"{clean}T23:59:59Z" if end_of_day else f"{clean}T00:00:00Z"
    return clean


def _validate_search_text(value: str, label: str) -> str:
    """Validates a short single-line search string for `git log --grep` / `-S`."""
    clean = str(value or "").strip()
    if not clean or len(clean) > 200 or "\0" in clean or "\n" in clean or "\r" in clean:
        raise SandboxError(f"{label} must be 1-200 single-line characters")
    return clean


def _format_numbered_lines(label: str, lines: Iterable[str], start_line: int, end_line: int) -> str:
    """Formats numbered lines within `MAX_READ_LINES` / `MAX_READ_CHARS` caps."""
    start = max(1, int(start_line))
    end = max(start, min(int(end_line), start + MAX_READ_LINES - 1))
    out: list[str] = []
    size = 0
    total = 0
    for number, line in enumerate(lines, 1):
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
    shown_end = min(end, total)
    header = f"{label} lines {start}-{shown_end} of {total}" if total else f"{label} (empty file)"
    return header + ("\n" + "\n".join(out) if out else "")


def _snippet_for_line(line: str, regex: re.Pattern[str] | None, max_chars: int) -> str:
    """Returns a compact snippet around the match on a long line."""
    text = line.strip()
    if len(text) <= max_chars:
        return text
    match = regex.search(line) if regex is not None else None
    start = max(0, match.start() - max_chars // 3) if match is not None else 0
    part = line[start:start + max_chars].strip()
    return ("…" if start > 0 else "") + part


def _literal_prefix(glob_pattern: str) -> str | None:
    """Returns the leading literal path prefix of a glob (before any wildcard), or None."""
    parts = glob_pattern.split("/")
    kept: list[str] = []
    for part in parts:
        if any(ch in part for ch in "*?["):
            break
        kept.append(part)
    if not kept:
        return None
    return "/".join(kept)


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

    def history_available(self) -> list[str]:
        """Game repos that exist on disk and have a `.git` directory."""
        return [
            name for name in HISTORY_REPO_NAMES
            if name in self.roots and self.roots[name].path.is_dir() and (self.roots[name].path / ".git").exists()
        ]

    def _root(self, repo: str) -> SourceRoot:
        root = self.roots.get(repo)
        if root is None or not root.path.is_dir():
            raise SandboxError(f"Unknown or unavailable repo {repo!r}. Available: {', '.join(self.available())}")
        return root

    def _history_root(self, repo: str) -> SourceRoot:
        """Validates that `repo` is a game code repo with git history."""
        root = self._root(repo)
        if root.name not in HISTORY_REPO_NAMES or root.allow is not None:
            raise SandboxError(
                f"Code history is only available for game repos ({', '.join(HISTORY_REPO_NAMES)}), not {repo!r}"
            )
        if not (root.path / ".git").exists():
            raise SandboxError(f"{repo!r} has no git history")
        return root

    def _git_bytes(
        self,
        root: SourceRoot,
        *args: str,
        check: bool = True,
        timeout: float = GIT_TIMEOUT_SECONDS,
    ) -> subprocess.CompletedProcess[bytes]:
        """Runs a read-only git command in `root.path` with a hard timeout."""
        try:
            done = subprocess.run(
                [*_git_base(), *args],
                cwd=root.path,
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise SandboxError(
                f"Git history command took over {timeout:g} seconds and was stopped. "
                "Narrow the path, date range, or search pattern."
            ) from None
        except OSError as e:
            raise SandboxError(f"Git failed in {root.name}: {e}") from None
        if check and done.returncode != 0:
            err = done.stderr.decode("utf-8", errors="replace").strip()[-300:]
            raise SandboxError(f"Git error in {root.name}: {err or f'exit {done.returncode}'}")
        return done

    def _git_text(
        self,
        root: SourceRoot,
        *args: str,
        check: bool = True,
        timeout: float = GIT_TIMEOUT_SECONDS,
    ) -> str:
        """Runs a read-only git command and returns UTF-8 stdout."""
        done = self._git_bytes(root, *args, check=check, timeout=timeout)
        return done.stdout.decode("utf-8", errors="replace")

    def _git_stream_bytes(
        self,
        root: SourceRoot,
        *args: str,
        max_bytes: int = MAX_GIT_STDOUT_BYTES,
        timeout: float = GIT_TIMEOUT_SECONDS,
    ) -> tuple[bytes, bool, int, bytes]:
        """Runs a read-only git command, reading at most `max_bytes` from stdout.

        Returns:
            `(stdout_bytes, was_capped, returncode, stderr_bytes)`.
        """
        timed_out = False
        try:
            proc = subprocess.Popen(
                [*_git_base(), *args],
                cwd=root.path,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as e:
            raise SandboxError(f"Git failed in {root.name}: {e}") from None

        def _kill() -> None:
            nonlocal timed_out
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(timeout, _kill)
        timer.daemon = True
        timer.start()
        chunks: list[bytes] = []
        total = 0
        capped = False
        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(min(65_536, max_bytes - total + 1))
                if not chunk:
                    break
                if total + len(chunk) > max_bytes:
                    keep = max_bytes - total
                    if keep > 0:
                        chunks.append(chunk[:keep])
                    capped = True
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    break
                chunks.append(chunk)
                total += len(chunk)
            # Close stdout first: a git that is still writing (we stopped reading, and
            # the kill missed it) then fails its write and exits, so stderr reaches EOF.
            proc.stdout.close()
            stderr = proc.stderr.read(4096) if proc.stderr is not None else b""
            rc = proc.wait()
        finally:
            timer.cancel()
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
        if timed_out:
            raise SandboxError(
                f"Git history command took over {timeout:g} seconds and was stopped. "
                "Narrow the path, date range, or search pattern."
            )
        return b"".join(chunks), capped, rc, stderr

    def _head_info(self, root: SourceRoot) -> dict[str, Any]:
        """Current `HEAD` commit SHA, ref label, date, unix timestamp, and shallow info."""
        line = self._git_text(root, "log", "-1", "--format=%H\x1f%cs\x1f%ct", "HEAD").strip()
        parts = line.split("\x1f")
        sha = parts[0] if parts else ""
        date = parts[1] if len(parts) > 1 else ""
        ts = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        ref = self._git_text(root, "describe", "--tags", "--exact-match", "HEAD", check=False).strip()
        if not ref:
            branch = self._git_text(root, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip()
            ref = branch if branch and branch != "HEAD" else ""
        shallow = self._git_text(root, "rev-parse", "--is-shallow-repository", check=False).strip() == "true"
        oldest_date: str | None = None
        if shallow:
            oldest_out = self._git_text(
                root, "log", "--max-parents=0", "-n", "1", "--format=%cs", "HEAD", check=False,
            ).strip()
            oldest_date = oldest_out or None
        return {
            "full_sha": sha,
            "sha": sha[:8],
            "ref": ref or None,
            "date": date,
            "ts": ts,
            "shallow": shallow,
            "oldest_commit_date": oldest_date,
        }

    def _resolve_ref(self, root: SourceRoot, ref: str) -> tuple[str, str, str]:
        """Validates and resolves `ref` to `(full_sha, short_sha, label)`, blocking later commits.

        Commits at or before `HEAD` (ancestors of `HEAD`) and historical side-branch release
        tags (not descended from `HEAD` and committed no later than `HEAD`) are allowed.
        Commits strictly ahead of `HEAD` or unreachable from `HEAD`/tags are refused.

        Args:
            root: Validated game history repo root.
            ref: Git ref string (`HEAD`, tag name, commit SHA, or `HEAD~N`).

        Returns:
            `(full_sha, short_sha, display_label)`.

        Raises:
            SandboxError: The ref doesn't exist or points to a later/unreleased commit.
        """
        clean = _validate_ref(ref)
        done = self._git_bytes(root, "rev-parse", "--verify", "--end-of-options", f"{clean}^{{commit}}", check=False)
        if done.returncode != 0:
            raise SandboxError(f"Unknown git ref {ref!r} in {root.name}")
        full_sha = done.stdout.decode("utf-8", errors="replace").strip()
        short_sha = full_sha[:8]
        if clean != "HEAD":
            is_anc = self._git_bytes(root, "merge-base", "--is-ancestor", full_sha, "HEAD", check=False)
            if is_anc.returncode != 0:
                # Reject any commit strictly descended from HEAD (unreleased commits on master/etc.).
                is_desc = self._git_bytes(root, "merge-base", "--is-ancestor", "HEAD", full_sha, check=False)
                if is_desc.returncode == 0:
                    raise SandboxError(
                        f"Ref {ref!r} is ahead of the current release in {root.name} and cannot be read"
                    )
                # Allow historical side-branch release tags committed at or before HEAD.
                tags = self._git_text(root, "tag", "--contains", full_sha, check=False).strip()
                if not tags:
                    raise SandboxError(
                        f"Ref {ref!r} is outside the released history of {root.name} and cannot be read"
                    )
                ref_ts_raw = self._git_text(root, "log", "-1", "--format=%ct", full_sha, check=False).strip()
                head_ts_raw = self._git_text(root, "log", "-1", "--format=%ct", "HEAD", check=False).strip()
                if not (ref_ts_raw.isdigit() and head_ts_raw.isdigit() and int(ref_ts_raw) <= int(head_ts_raw)):
                    raise SandboxError(
                        f"Ref {ref!r} is newer than the current release in {root.name} and cannot be read"
                    )
        label = clean if clean != "HEAD" else short_sha
        return full_sha, short_sha, label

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

    def glob(self, repo: str, pattern: str, limit: int = 50, ref: str | None = None) -> list[str]:
        """Files whose path matches a glob such as `**/*Dungeon*.cs`.

        Args:
            repo: Repository name.
            pattern: Relative glob pattern.
            limit: Maximum paths to return (1-200).
            ref: Optional git ref (game repos only) to list files from an older version.

        Returns:
            Matching relative POSIX file paths.
        """
        if ref is not None:
            return self._glob_at_ref(repo, pattern, limit, ref)
        root = self._root(repo)
        pattern = _normalize_rel(pattern)
        limit = max(1, min(int(limit), 200))
        return [rel for rel, _ in self._walk(root) if _matches(rel, pattern)][:limit]

    def _glob_at_ref(self, repo: str, pattern: str, limit: int, ref: str) -> list[str]:
        root = self._history_root(repo)
        pattern = _normalize_rel(pattern)
        limit = max(1, min(int(limit), 200))
        full_sha, _, _ = self._resolve_ref(root, ref)
        raw = self._git_bytes(root, "ls-tree", "-r", "--name-only", "-z", full_sha).stdout
        matches: list[str] = []
        for entry in raw.split(b"\0"):
            if not entry:
                continue
            rel = entry.decode("utf-8", errors="replace")
            parts = rel.split("/")
            if any(p in SKIP_DIRS or p in DENIED_NAMES for p in parts):
                continue
            if not _is_allowed(root, rel):
                continue
            if _matches(rel, pattern):
                matches.append(rel)
                if len(matches) >= limit:
                    break
        return matches

    def grep(
        self,
        repo: str,
        pattern: str,
        path_glob: str | None = None,
        limit: int = 30,
        ref: str | None = None,
    ) -> dict[str, Any]:
        """Lines matching a regex (or the literal text if it isn't a valid regex).

        The working-tree search runs in a child process (`grep_worker.py`) and is killed
        after `GREP_TIMEOUT_SECONDS`. When `ref` is passed (game repos only), searches that
        commit's tree directly with `git grep` without touching the working tree.

        Args:
            repo: Repository name.
            pattern: Regex or literal pattern (1-300 chars).
            path_glob: Optional relative glob narrowing searched files.
            limit: Maximum matches to return (1-100).
            ref: Optional git ref (game repos only) to search an older version.

        Returns:
            `{"matches": [{"path", "line", "text"}, ...], "truncated": bool}`.
        """
        if ref is not None:
            return self._grep_at_ref(repo, pattern, path_glob, limit, ref)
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

    def _grep_at_ref(
        self,
        repo: str,
        pattern: str,
        path_glob: str | None,
        limit: int,
        ref: str,
    ) -> dict[str, Any]:
        root = self._history_root(repo)
        if not pattern or len(pattern) > 300 or "\0" in pattern or "\n" in pattern or "\r" in pattern:
            raise SandboxError("Pattern must be 1-300 single-line characters")
        cleaned = trim_wildcards(pattern)
        glob_pattern = _normalize_rel(path_glob) if path_glob else None
        limit = max(1, min(int(limit), 100))
        full_sha, _, _ = self._resolve_ref(root, ref)

        compiled: re.Pattern[str] | None = None
        is_valid_regex = True
        try:
            compiled = re.compile(cleaned)
        except re.error:
            is_valid_regex = False
            compiled = re.compile(re.escape(cleaned))

        # Try PCRE2 (-P) first for Python-like \s/\d/(?i), then -E, then fixed-string -F.
        attempts: list[tuple[list[str], str]] = []
        if is_valid_regex:
            attempts.append((["-P"], cleaned))
            ere_flags: list[str] = ["-E"]
            ere_pat = cleaned
            if ere_pat.startswith("(?i)"):
                ere_flags.append("-i")
                ere_pat = ere_pat[4:]
            attempts.append((ere_flags, ere_pat))
        attempts.append((["-F"], cleaned))

        prefix = _literal_prefix(glob_pattern) if glob_pattern else None
        path_args = ["--", prefix] if prefix else []

        last_err = ""
        for mode_flags, pat in attempts:
            cmd = [
                *_git_base(), "grep", "-n", "-I", "--no-color", "-z",
                *mode_flags, "-e", pat, full_sha, *path_args,
            ]
            timed_out = False
            try:
                proc = subprocess.Popen(cmd, cwd=root.path, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except OSError as e:
                raise SandboxError(f"Git search failed in {root.name}: {e}") from None

            def _kill() -> None:
                nonlocal timed_out
                timed_out = True
                try:
                    proc.kill()
                except OSError:
                    pass

            timer = threading.Timer(GREP_TIMEOUT_SECONDS, _kill)
            timer.daemon = True
            timer.start()
            matches: list[dict[str, Any]] = []
            truncated = False
            bytes_read = 0
            try:
                assert proc.stdout is not None
                sha_prefix = f"{full_sha}:".encode("utf-8")
                while True:
                    raw_line = proc.stdout.readline()
                    if not raw_line:
                        break
                    bytes_read += len(raw_line)
                    parts = raw_line.rstrip(b"\r\n").split(b"\0", 2)
                    if len(parts) != 3:
                        continue
                    file_part, lineno_part, text_part = parts
                    if file_part.startswith(sha_prefix):
                        rel = file_part[len(sha_prefix):].decode("utf-8", errors="replace")
                    else:
                        rel = file_part.decode("utf-8", errors="replace").split(":", 1)[-1]
                    rel_parts = rel.split("/")
                    if any(p in SKIP_DIRS or p in DENIED_NAMES for p in rel_parts):
                        continue
                    if not _is_allowed(root, rel):
                        continue
                    if PurePosixPath(rel).suffix.lower() in BINARY_SUFFIXES:
                        continue
                    if glob_pattern and not _matches(rel, glob_pattern):
                        continue
                    try:
                        lineno = int(lineno_part)
                    except ValueError:
                        continue
                    if len(matches) >= limit:
                        truncated = True
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        break
                    text = text_part.decode("utf-8", errors="replace")
                    matches.append({
                        "path": rel,
                        "line": lineno,
                        "text": _snippet_for_line(text, compiled, MAX_LINE_CHARS),
                    })
                    if bytes_read >= MAX_GIT_STDOUT_BYTES:
                        truncated = True
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        break
                # Close stdout first, as in `_git_stream_bytes`.
                proc.stdout.close()
                stderr = proc.stderr.read(4096) if proc.stderr is not None else b""
                rc = proc.wait()
            finally:
                timer.cancel()
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

            if timed_out:
                raise SandboxError(
                    f"The search took over {GREP_TIMEOUT_SECONDS} seconds and was stopped. Use a simpler pattern, "
                    "without '.*' around words, or narrow it with path_glob"
                )
            if truncated or rc in (0, 1):
                return {"matches": matches, "truncated": truncated}
            last_err = stderr.decode("utf-8", errors="replace").strip()[-300:]

        raise SandboxError(f"The search failed in {root.name}: {last_err}")

    def read_at_ref(
        self,
        repo: str,
        path: str,
        ref: str,
        start_line: int = 1,
        end_line: int = MAX_READ_LINES,
    ) -> tuple[str, str, str]:
        """Reads numbered lines of a file at an earlier git ref (game repos only).

        Args:
            repo: Game repository name.
            path: Relative POSIX path to the file.
            ref: Git ref (tag, commit SHA, or `HEAD~N`).
            start_line: First 1-based line number to include.
            end_line: Last 1-based line number to include (capped to `MAX_READ_LINES`).

        Returns:
            `(relative_path, short_sha, formatted_text)`.

        Raises:
            SandboxError: The repo/ref/path is refused, missing, binary, or too large.
        """
        root = self._history_root(repo)
        rel = _normalize_rel(path)
        if not _is_allowed(root, rel):
            raise SandboxError(f"{path!r} is not readable in {repo}")
        if PurePosixPath(rel).suffix.lower() in BINARY_SUFFIXES:
            raise SandboxError("Binary files can't be read")
        full_sha, short_sha, ref_label = self._resolve_ref(root, ref)
        spec = f"{full_sha}:{rel}"
        kind_done = self._git_bytes(root, "cat-file", "-t", spec, check=False)
        if kind_done.returncode != 0:
            raise SandboxError(f"No such file {path!r} in {repo} at {ref_label}")
        obj_type = kind_done.stdout.decode("utf-8", errors="replace").strip()
        if obj_type != "blob":
            raise SandboxError(f"{path!r} in {repo} at {ref_label} is not a regular file ({obj_type})")
        size_raw = self._git_text(root, "cat-file", "-s", spec).strip()
        if size_raw.isdigit() and int(size_raw) > MAX_HISTORY_BLOB_BYTES:
            raise SandboxError(f"{path!r} at {ref_label} is too large to read (> {MAX_HISTORY_BLOB_BYTES // (1024 * 1024)} MiB)")
        data = self._git_bytes(root, "cat-file", "blob", spec).stdout
        if b"\0" in data[:1024]:
            raise SandboxError("Binary files can't be read")
        lines = data.decode("utf-8", errors="replace").splitlines()
        label = f"{repo}@{ref_label}:{rel}"
        return rel, short_sha, _format_numbered_lines(label, lines, start_line, end_line)

    def read(
        self,
        repo: str,
        path: str,
        start_line: int = 1,
        end_line: int = MAX_READ_LINES,
        ref: str | None = None,
    ) -> tuple[str, str]:
        """Numbered lines from a file, at most 200 lines / 16 KB. Returns (relative path, text)."""
        if ref is not None:
            rel, _, text = self.read_at_ref(repo, path, ref, start_line, end_line)
            return rel, text
        _root, target, rel = self.resolve(repo, path)
        if not target.is_file():
            raise SandboxError(f"No such file {path!r} in {repo}")
        if target.suffix.lower() in BINARY_SUFFIXES:
            raise SandboxError("Binary files can't be read")
        with target.open("r", encoding="utf-8", errors="replace") as f:
            text = _format_numbered_lines(f"{repo}:{rel}", f, start_line, end_line)
        return rel, text

    def refs(self, repo: str, query: str | None = None, limit: int = 30) -> dict[str, Any]:
        """Lists released git tags (newest first) and current `HEAD` for a game repo.

        Tags ahead of `HEAD` (descendants of `HEAD`, or side-branch tags newer than `HEAD`)
        are excluded so unreleased versions cannot be surfaced.

        Args:
            repo: Game repository name (`ravenfall_legacy`, `ravennest`, or `ravenbot`).
            query: Optional case-insensitive substring or glob filter matched on tag name/subject.
            limit: Maximum tags to return (1-100).

        Returns:
            Dict with `repo`, `head`, `shallow`, `refs`, `total_matching`, `truncated`, and
            optional `oldest_commit_date` / `hint`.
        """
        root = self._history_root(repo)
        limit = max(1, min(int(limit), MAX_REFS_LIMIT))
        head = self._head_info(root)
        head_sha = head["full_sha"]
        head_ts = head["ts"]

        merged_tags = set(self._git_text(root, "tag", "--merged", "HEAD", check=False).splitlines())
        descendant_tags = set(self._git_text(root, "tag", "--contains", "HEAD", check=False).splitlines())
        raw = self._git_text(
            root,
            "for-each-ref",
            "--sort=-creatordate",
            "--format=%(refname:short)%1f%(*objectname)%1f%(objectname)%1f%(creatordate:short)%1f%(creatordate:unix)%1f%(contents:subject)",
            "refs/tags",
            check=False,
        )
        all_tags: list[dict[str, Any]] = []
        for line in raw.splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f", 5)
            if len(parts) < 5:
                continue
            name, deref, obj, date_str, ts_raw = parts[:5]
            subject = parts[5].strip() if len(parts) > 5 else ""
            commit_sha = deref or obj
            ts = int(ts_raw) if ts_raw.isdigit() else 0
            if commit_sha != head_sha:
                if name in descendant_tags:
                    continue
                if name not in merged_tags and ts > head_ts:
                    continue
            all_tags.append({
                "ref": name,
                "sha": commit_sha[:8],
                "date": date_str,
                "subject": subject[:160],
            })

        q = str(query or "").strip().lower()
        if q:
            has_glob = any(ch in q for ch in "*?[")
            filtered = [
                t for t in all_tags
                if (fnmatch.fnmatch(t["ref"].lower(), q) if has_glob else (q in t["ref"].lower() or q in t["subject"].lower()))
            ]
        else:
            filtered = all_tags

        out: dict[str, Any] = {
            "repo": repo,
            "head": {"sha": head["sha"], "ref": head["ref"], "date": head["date"]},
            "shallow": head["shallow"],
            "refs": filtered[:limit],
            "total_matching": len(filtered),
            "truncated": len(filtered) > limit,
        }
        if head["oldest_commit_date"]:
            out["oldest_commit_date"] = head["oldest_commit_date"]
        if not all_tags:
            out["hint"] = (
                "This repo has no release tags. Call src_refs('ravenfall_legacy') to find game release dates, "
                "then query this repo with src_log(until=...) or src_log(since=..., until=...)."
            )
        return out

    def log(
        self,
        repo: str,
        path: str | None = None,
        ref: str | None = None,
        since_ref: str | None = None,
        since: str | None = None,
        until: str | None = None,
        grep: str | None = None,
        search: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Lists commits in a game repo, newest first.

        Args:
            repo: Game repository name.
            path: Optional relative file or folder path (uses `--follow` for single files).
            ref: Upper-bound ref (default `HEAD`).
            since_ref: Optional lower-bound ref (walks `since_ref..ref`).
            since: Optional inclusive lower ISO date (`YYYY-MM-DD`).
            until: Optional inclusive upper ISO date (`YYYY-MM-DD`).
            grep: Optional case-insensitive fixed-string filter on commit messages.
            search: Optional literal pickaxe (`git log -S`) matching commits that added/removed text.
            limit: Maximum commits to return (1-50).

        Returns:
            Dict with `repo`, `ref`, `commits`, `truncated`, `shallow`, and optional `oldest_commit_date`.
        """
        root = self._history_root(repo)
        limit = max(1, min(int(limit), MAX_LOG_LIMIT))
        head = self._head_info(root)
        end_sha, _, end_label = self._resolve_ref(root, ref or "HEAD")
        if since_ref:
            start_sha, _, start_label = self._resolve_ref(root, since_ref)
            rev_arg = f"{start_sha}..{end_sha}"
            range_label = f"{start_label}..{end_label}"
        else:
            rev_arg = end_sha
            range_label = end_label

        rel_path: str | None = None
        if path:
            rel_path = _normalize_rel(path)
            if not _is_allowed(root, rel_path):
                raise SandboxError(f"{path!r} is not readable in {repo}")

        args = [
            "log",
            f"-n{limit + 1}",
            "--date=short",
            "--name-status",
            "-M",
            "--format=%x1e%H%x1f%cs%x1f%s%x1f%b%x1f",
        ]
        if rel_path and not rel_path.endswith("/") and not any(ch in rel_path for ch in "*?["):
            args.append("--follow")
        if since:
            args.append(f"--since={_validate_iso_date(since, end_of_day=False)}")
        if until:
            args.append(f"--until={_validate_iso_date(until, end_of_day=True)}")
        if grep:
            clean_grep = _validate_search_text(grep, "grep")
            args.extend(["--fixed-strings", "--regexp-ignore-case", f"--grep={clean_grep}"])
        if search:
            clean_search = _validate_search_text(search, "search")
            args.append(f"-S{clean_search}")
        args.append(rev_arg)
        if rel_path:
            args.extend(["--", rel_path])

        raw = self._git_text(root, *args)
        commits: list[dict[str, Any]] = []
        for record in raw.split("\x1e"):
            if not record.strip():
                continue
            fields = record.split("\x1f", 4)
            if len(fields) < 4:
                continue
            full_sha = fields[0].strip()
            date_str = fields[1].strip()
            subject = fields[2].strip()
            body = fields[3].strip()
            files_block = fields[4] if len(fields) > 4 else ""
            if len(body) > MAX_LOG_BODY_CHARS:
                body = body[:MAX_LOG_BODY_CHARS] + "…"
            files: list[dict[str, str]] = []
            extra_files = 0
            for fline in files_block.splitlines():
                fline = fline.strip()
                if not fline:
                    continue
                fparts = fline.split("\t")
                if len(fparts) < 2:
                    continue
                status = fparts[0]
                if status[:1] in ("R", "C") and len(fparts) >= 3:
                    old_p, new_p = fparts[1], fparts[2]
                    if not (_is_allowed(root, new_p) and _is_allowed(root, old_p)):
                        continue
                    if PurePosixPath(new_p).suffix.lower() in BINARY_SUFFIXES:
                        continue
                    entry = {"status": status, "old_path": old_p, "path": new_p}
                else:
                    file_p = fparts[1]
                    if not _is_allowed(root, file_p):
                        continue
                    if PurePosixPath(file_p).suffix.lower() in BINARY_SUFFIXES:
                        continue
                    entry = {"status": status, "path": file_p}
                if len(files) < MAX_LOG_FILES_PER_COMMIT:
                    files.append(entry)
                else:
                    extra_files += 1
            item: dict[str, Any] = {
                "sha": full_sha[:8],
                "date": date_str,
                "subject": subject,
                "files": files,
            }
            if body:
                item["body"] = body
            if extra_files:
                item["files_truncated"] = extra_files
            commits.append(item)

        truncated = len(commits) > limit
        out: dict[str, Any] = {
            "repo": repo,
            "ref": range_label,
            "commits": commits[:limit],
            "truncated": truncated,
            "shallow": head["shallow"],
        }
        if head["oldest_commit_date"]:
            out["oldest_commit_date"] = head["oldest_commit_date"]
        return out

    def diff(
        self,
        repo: str,
        from_ref: str | None = None,
        to_ref: str | None = None,
        *,
        commit: str | None = None,
        path: str | None = None,
        stat_only: bool = False,
        context_lines: int = 3,
        start_line: int = 1,
        end_line: int = MAX_DIFF_LINES,
    ) -> dict[str, Any]:
        """Compares two refs or inspects one commit's changes in a game repo.

        When `path` is omitted (or `stat_only=True`), returns a compact file summary
        (`status`, `additions`, `deletions`, capped at `MAX_DIFF_FILES`). When `path` is
        provided and `stat_only=False`, returns a paginated unified diff capped at
        `MAX_DIFF_LINES` / `MAX_DIFF_CHARS`.

        Args:
            repo: Game repository name.
            from_ref: Base ref (mutually exclusive with `commit`).
            to_ref: Target ref (defaults to `HEAD`; mutually exclusive with `commit`).
            commit: Single commit ref to diff against its first parent.
            path: Optional relative file or folder path.
            stat_only: Return file summary even when `path` is provided.
            context_lines: Unified diff context lines (0-10).
            start_line: First 1-based diff line to return.
            end_line: Last 1-based diff line to return.

        Returns:
            Summary dict or paginated unified diff dict.
        """
        root = self._history_root(repo)
        if commit is not None:
            if from_ref is not None or to_ref is not None:
                raise SandboxError("Pass either commit or from_ref/to_ref, not both")
            to_sha, to_short, to_label = self._resolve_ref(root, commit)
            parent_done = self._git_bytes(root, "rev-parse", "--verify", "--quiet", f"{to_sha}^", check=False)
            if parent_done.returncode == 0:
                from_sha = parent_done.stdout.decode("utf-8", errors="replace").strip()
                from_label = f"{to_short}^"
            else:
                from_sha = _EMPTY_TREE_SHA
                from_label = "(root)"
        else:
            if not from_ref:
                raise SandboxError("Pass from_ref (or commit) to diff")
            from_sha, _, from_label = self._resolve_ref(root, from_ref)
            to_sha, _, to_label = self._resolve_ref(root, to_ref or "HEAD")

        rel_path: str | None = None
        if path:
            rel_path = _normalize_rel(path)
            if not _is_allowed(root, rel_path):
                raise SandboxError(f"{path!r} is not readable in {repo}")

        path_args = ["--", rel_path] if rel_path else []
        if rel_path is None or stat_only:
            ns_raw = self._git_text(
                root, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "-M", "--name-status",
                from_sha, to_sha, *path_args,
            )
            num_raw = self._git_text(
                root, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "-M", "--numstat",
                from_sha, to_sha, *path_args,
            )
            stats_by_path: dict[str, tuple[int | None, int | None]] = {}
            for nline in num_raw.splitlines():
                nparts = nline.split("\t")
                if len(nparts) < 3:
                    continue
                add_s, del_s = nparts[0], nparts[1]
                # For renames git numstat prints "old => new" or "{a => b}"; match on the last path
                key = nparts[-1]
                adds = int(add_s) if add_s.isdigit() else None
                dels = int(del_s) if del_s.isdigit() else None
                stats_by_path[key] = (adds, dels)

            files: list[dict[str, Any]] = []
            binary_skipped = 0
            for line in ns_raw.splitlines():
                if not line.strip():
                    continue
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                status = parts[0]
                if status[:1] in ("R", "C") and len(parts) >= 3:
                    old_p, new_p = parts[1], parts[2]
                    if not (_is_allowed(root, new_p) and _is_allowed(root, old_p)):
                        continue
                    if PurePosixPath(new_p).suffix.lower() in BINARY_SUFFIXES:
                        binary_skipped += 1
                        continue
                    entry: dict[str, Any] = {"status": status, "old_path": old_p, "path": new_p}
                    stat_key = new_p
                else:
                    file_p = parts[1]
                    if not _is_allowed(root, file_p):
                        continue
                    if PurePosixPath(file_p).suffix.lower() in BINARY_SUFFIXES:
                        binary_skipped += 1
                        continue
                    entry = {"status": status, "path": file_p}
                    stat_key = file_p
                if stat_key in stats_by_path:
                    adds, dels = stats_by_path[stat_key]
                    if adds is not None:
                        entry["additions"] = adds
                    if dels is not None:
                        entry["deletions"] = dels
                files.append(entry)

            total_files = len(files)
            out: dict[str, Any] = {
                "repo": repo,
                "from_ref": from_label,
                "to_ref": to_label,
                "files": files[:MAX_DIFF_FILES],
                "total_files": total_files,
                "truncated": total_files > MAX_DIFF_FILES,
            }
            if binary_skipped:
                out["binary_or_asset_files_skipped"] = binary_skipped
            if rel_path:
                out["path"] = rel_path
            elif total_files:
                out["note"] = "Pass path=<file> to view the unified diff for a specific file."
            return out

        if PurePosixPath(rel_path).suffix.lower() in BINARY_SUFFIXES:
            raise SandboxError("Binary files can't be diffed")
        ctx = max(0, min(int(context_lines), 10))
        raw_bytes, output_capped, rc, stderr = self._git_stream_bytes(
            root, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "-M", f"-U{ctx}",
            from_sha, to_sha, *path_args,
        )
        if not output_capped and rc != 0:
            err = stderr.decode("utf-8", errors="replace").strip()[-300:]
            raise SandboxError(f"Git diff failed in {root.name}: {err or f'exit {rc}'}")
        diff_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
        total = len(diff_lines)
        start = max(1, int(start_line))
        end = max(start, min(int(end_line), start + MAX_DIFF_LINES - 1))
        shown: list[str] = []
        size = 0
        last = start - 1
        for number in range(start, min(end, total) + 1):
            line = diff_lines[number - 1]
            if size + len(line) > MAX_DIFF_CHARS:
                break
            shown.append(line)
            size += len(line) + 1
            last = number
        has_more = (last < total) or output_capped
        result: dict[str, Any] = {
            "repo": repo,
            "from_ref": from_label,
            "to_ref": to_label,
            "path": rel_path,
            "total_lines": total,
            "showing_lines": f"{start}-{last}" if shown else "0-0",
            "diff": "\n".join(shown),
            "truncated": has_more,
        }
        if last < total:
            result["next_start_line"] = last + 1
        if output_capped:
            result["output_capped"] = True
        return result


@dataclass
class SourceSession:
    """A researcher job's view of the sandbox; it remembers which files were read.

    Sources cited in KB notes must be among `read_files` (as `repo:path`, read at `HEAD`).
    Historical reads (`ref` passed) are recorded separately in `historical_reads` so older
    code cannot be cited as current KB truth without verifying `HEAD`.
    """

    sandbox: SourceSandbox
    read_files: set[str] = field(default_factory=set)
    historical_reads: set[str] = field(default_factory=set)
    used_history: bool = False

    def glob(self, repo: str, pattern: str, limit: int = 50, ref: str | None = None) -> list[str]:
        if ref is not None:
            self.used_history = True
        return self.sandbox.glob(repo, pattern, limit, ref=ref)

    def grep(
        self,
        repo: str,
        pattern: str,
        path_glob: str | None = None,
        limit: int = 30,
        ref: str | None = None,
    ) -> dict[str, Any]:
        if ref is not None:
            self.used_history = True
        return self.sandbox.grep(repo, pattern, path_glob, limit, ref=ref)

    def read(
        self,
        repo: str,
        path: str,
        start_line: int = 1,
        end_line: int = MAX_READ_LINES,
        ref: str | None = None,
    ) -> str:
        if ref is not None:
            self.used_history = True
            rel, short_sha, text = self.sandbox.read_at_ref(repo, path, ref, start_line, end_line)
            self.historical_reads.add(f"{repo}@{short_sha}:{rel}")
            return text
        rel, text = self.sandbox.read(repo, path, start_line, end_line)
        self.read_files.add(f"{repo}:{rel}")
        return text

    def refs(self, repo: str, query: str | None = None, limit: int = 30) -> dict[str, Any]:
        self.used_history = True
        return self.sandbox.refs(repo, query=query, limit=limit)

    def log(
        self,
        repo: str,
        path: str | None = None,
        ref: str | None = None,
        since_ref: str | None = None,
        since: str | None = None,
        until: str | None = None,
        grep: str | None = None,
        search: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        self.used_history = True
        return self.sandbox.log(
            repo,
            path=path,
            ref=ref,
            since_ref=since_ref,
            since=since,
            until=until,
            grep=grep,
            search=search,
            limit=limit,
        )

    def diff(
        self,
        repo: str,
        from_ref: str | None = None,
        to_ref: str | None = None,
        *,
        commit: str | None = None,
        path: str | None = None,
        stat_only: bool = False,
        context_lines: int = 3,
        start_line: int = 1,
        end_line: int = MAX_DIFF_LINES,
    ) -> dict[str, Any]:
        self.used_history = True
        return self.sandbox.diff(
            repo,
            from_ref=from_ref,
            to_ref=to_ref,
            commit=commit,
            path=path,
            stat_only=stat_only,
            context_lines=context_lines,
            start_line=start_line,
            end_line=end_line,
        )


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
