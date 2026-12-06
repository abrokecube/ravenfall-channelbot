"""Keeps the local clones of the game sources current.

- `ravenfall_legacy` is pinned to the latest release tag (GitHub's latest release,
  or the newest tag if that can't be read), checked out as a detached HEAD.
- `ravennest` fast-forwards to the latest commit of the default branch.
- `ravenbot` is pinned to the last commit of its default branch from before the game
  release `ravenfall_legacy` is on (when GitHub published that release, or the tag's
  commit date if that can't be read), checked out as a detached HEAD. RavenBot has no
  release tags of its own, and its branch runs ahead of what towns run.

A missing clone is cloned on its first sync. Git runs in worker threads, one sync
per repo at a time.
"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Literal

import aiohttp

from bot.clients.session import get_session

logger = logging.getLogger(__name__)

SyncMode = Literal["release_tag", "branch", "release_date"]
GITHUB_RE = re.compile(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$")


@dataclass(frozen=True)
class SourceRepoConfig:
    """One tracked repo.

    Attributes:
        name: "ravenfall_legacy", "ravennest" or "ravenbot".
        path: The local clone.
        url: The upstream git URL.
        mode: "release_tag", "branch" or "release_date".
        interval_minutes: How often the background loop syncs it.
        follows: For "release_date", the "release_tag" repo whose release date pins this one.
    """

    name: str
    path: str
    url: str
    mode: SyncMode
    interval_minutes: int = 60
    follows: str = ""


@dataclass
class SyncResult:
    """What one sync did."""

    repo: str
    old_sha: str | None = None
    new_sha: str | None = None
    old_ref: str | None = None
    new_ref: str | None = None
    cloned: bool = False
    error: str | None = None

    @property
    def changed(self) -> bool:
        """Whether an existing clone moved to a different commit."""
        return bool(self.old_sha and self.new_sha and self.old_sha != self.new_sha)

    def describe(self) -> str:
        """A short line for chat, e.g. `ravennest a1b2c3d..e4f5g6h`."""
        if self.error:
            return f"{self.repo}: failed ({self.error[:80]})"
        if self.cloned:
            return f"{self.repo}: cloned at {self.new_ref or _short(self.new_sha)}"
        if self.changed:
            if self.old_ref != self.new_ref and self.new_ref:
                return f"{self.repo}: {self.old_ref or _short(self.old_sha)} -> {self.new_ref}"
            return f"{self.repo}: {_short(self.old_sha)}..{_short(self.new_sha)}"
        return f"{self.repo}: up to date ({self.new_ref or _short(self.new_sha)})"


def _short(sha: str | None) -> str:
    return sha[:7] if sha else "?"


async def github_latest_release(url: str) -> str | None:
    """The tag of the repo's latest GitHub release, or None."""
    match = GITHUB_RE.search(url)
    if not match:
        return None
    owner, repo = match.groups()
    try:
        request = get_session().get(
            f"https://api.github.com/repos/{owner}/{repo}/releases/latest",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "ravenfall-channelbot"},
            timeout=aiohttp.ClientTimeout(total=15),
        )
        async with request as response:
            if response.status != 200:
                return None
            data = await response.json()
    except Exception:
        logger.warning("Couldn't read the latest release of %s", url, exc_info=True)
        return None
    tag = data.get("tag_name") if isinstance(data, dict) else None
    return str(tag) if tag else None


async def github_release_published(url: str, tag: str) -> str | None:
    """When the repo's GitHub release of `tag` was published (ISO 8601), or None."""
    match = GITHUB_RE.search(url)
    if not match:
        return None
    owner, repo = match.groups()
    try:
        request = get_session().get(
            f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "ravenfall-channelbot"},
            timeout=aiohttp.ClientTimeout(total=15),
        )
        async with request as response:
            if response.status != 200:
                return None
            data = await response.json()
    except Exception:
        logger.warning("Couldn't read the %s release of %s", tag, url, exc_info=True)
        return None
    published = data.get("published_at") if isinstance(data, dict) else None
    return str(published) if published else None


class GitError(Exception):
    """A git command failed."""


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    if check and result.returncode != 0:
        raise GitError(f"git {' '.join(args[:3])}: {result.stderr.strip()[:300]}")
    return result.stdout.strip()


class SourceSyncer:
    """Syncs the tracked repos.

    Args:
        repos: The repos to track. Ones with no path are ignored.
        latest_release: Looks up a repo URL's latest release tag; None falls back to the newest tag.
        release_published: Looks up when a repo URL's release of a tag was published; None (or
            no answer) falls back to the tag's commit date.
    """

    def __init__(
        self,
        repos: list[SourceRepoConfig],
        *,
        latest_release: Callable[[str], Awaitable[str | None]] | None = github_latest_release,
        release_published: Callable[[str, str], Awaitable[str | None]] | None = github_release_published,
    ):
        self.repos = {r.name: r for r in repos if r.path}
        self.latest_release = latest_release
        self.release_published = release_published
        self._published: dict[tuple[str, str], str] = {}
        self._locks = {name: threading.Lock() for name in self.repos}
        self.last_sync: dict[str, float] = {}
        self.last_result: dict[str, SyncResult] = {}

    def names(self) -> list[str]:
        return list(self.repos)

    # Reading state

    def _head(self, path: Path) -> tuple[str | None, str | None]:
        if not (path / ".git").exists():
            return None, None
        sha = _git(path, "rev-parse", "HEAD", check=False) or None
        ref = _git(path, "describe", "--tags", "--exact-match", check=False) or None
        if ref is None:
            branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD", check=False)
            ref = branch if branch and branch != "HEAD" else None
        return sha, ref

    def state_sync(self, name: str) -> dict[str, str | None]:
        repo = self.repos.get(name)
        if repo is None:
            return {"sha": None, "ref": None}
        sha, ref = self._head(Path(repo.path))
        return {"sha": sha, "ref": ref}

    async def state(self) -> dict[str, dict[str, str | None]]:
        """Each repo's current sha and ref (tag or branch)."""
        return {name: await asyncio.to_thread(self.state_sync, name) for name in self.repos}

    async def stamps(self) -> dict[str, str | None]:
        """The version stamps for KB notes."""
        state = await self.state()
        legacy = state.get("ravenfall_legacy", {})
        return {
            "game_version": legacy.get("ref") or _short(legacy.get("sha")) if legacy.get("sha") else None,
            "ravennest_sha": _short(state["ravennest"]["sha"]) if state.get("ravennest", {}).get("sha") else None,
            "ravenbot_sha": _short(state["ravenbot"]["sha"]) if state.get("ravenbot", {}).get("sha") else None,
        }

    def changed_files(self, name: str, old_sha: str, new_sha: str) -> list[str]:
        """Paths changed between two commits."""
        path = Path(self.repos[name].path)
        out = _git(path, "diff", "--name-only", f"{old_sha}..{new_sha}")
        return [line.strip() for line in out.splitlines() if line.strip()]

    def log_stat(self, name: str, old_sha: str, new_sha: str, max_chars: int = 12_000) -> str:
        """`git log --stat` between two commits, cut at `max_chars`."""
        path = Path(self.repos[name].path)
        out = _git(path, "log", "--stat", "--no-color", "--format=commit %h%n%s%n%b", f"{old_sha}..{new_sha}")
        if len(out) > max_chars:
            out = out[:max_chars] + f"\n… (truncated {len(out) - max_chars} chars)"
        return out

    # Syncing

    def _default_branch(self, path: Path) -> str:
        head = _git(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
        if not head:
            _git(path, "remote", "set-head", "origin", "--auto", check=False)
            head = _git(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
        if head.startswith("origin/"):
            return head[len("origin/"):]
        current = _git(path, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        if current and current != "HEAD":
            return current
        raise GitError("Couldn't work out the default branch")

    def _newest_tag(self, path: Path) -> str | None:
        out = _git(path, "for-each-ref", "--sort=-creatordate", "--format=%(refname:short)", "refs/tags", check=False)
        return out.splitlines()[0].strip() if out else None

    def _current_tag(self, name: str) -> tuple[str, str] | None:
        """The tag a tracked clone is checked out at, and that tag's commit date."""
        path = Path(self.repos[name].path)
        if not (path / ".git").exists():
            return None
        tag = _git(path, "describe", "--tags", "--exact-match", check=False)
        if not tag:
            return None
        return tag, _git(path, "log", "-1", "--format=%cI", f"refs/tags/{tag}")

    async def _release_cutoff(self, repo: SourceRepoConfig) -> str:
        """The time a "release_date" repo is pinned to: when its followed repo's current release came out."""
        followed = self.repos.get(repo.follows)
        if followed is None:
            raise GitError(f"follows {repo.follows or 'nothing'}, which is not configured")
        current = await asyncio.to_thread(self._current_tag, followed.name)
        if current is None:
            raise GitError(f"{followed.name} is not on a release tag yet")
        tag, tag_date = current
        key = (followed.url, tag)
        if key not in self._published and self.release_published is not None:
            published = await self.release_published(followed.url, tag)
            if published:
                self._published[key] = published
        return self._published.get(key, tag_date)

    def _sync_sync(self, repo: SourceRepoConfig, release_tag: str | None, cutoff: str | None = None) -> SyncResult:
        path = Path(repo.path)
        result = SyncResult(repo.name)
        with self._locks[repo.name]:
            if not (path / ".git").exists():
                if path.exists() and any(path.iterdir()):
                    raise GitError(f"{path} exists but is not a git clone")
                if not repo.url:
                    raise GitError("No clone and no upstream URL")
                path.parent.mkdir(parents=True, exist_ok=True)
                _git(path.parent, "clone", "--quiet", repo.url, str(path))
                result.cloned = True
            else:
                result.old_sha, result.old_ref = self._head(path)
            if repo.mode == "release_tag":
                _git(path, "fetch", "--quiet", "--tags", "--force", "origin")
                tag = release_tag or self._newest_tag(path)
                if not tag:
                    raise GitError("No release tags found")
                _git(path, "checkout", "--quiet", "--detach", f"refs/tags/{tag}")
            elif repo.mode == "release_date":
                _git(path, "fetch", "--quiet", "--prune", "origin")
                branch = self._default_branch(path)
                sha = _git(path, "rev-list", "-1", "--first-parent", f"--before={cutoff}", f"origin/{branch}")
                if not sha:
                    raise GitError(f"No {branch} commit from before {cutoff}")
                _git(path, "checkout", "--quiet", "--detach", sha)
            else:
                _git(path, "fetch", "--quiet", "--prune", "origin")
                branch = self._default_branch(path)
                current = _git(path, "rev-parse", "--abbrev-ref", "HEAD", check=False)
                if current != branch:
                    _git(path, "checkout", "--quiet", branch)
                _git(path, "merge", "--ff-only", "--quiet", f"origin/{branch}")
            result.new_sha, result.new_ref = self._head(path)
        return result

    async def sync(self, name: str) -> SyncResult:
        """Syncs one repo. Errors are returned in the result, not raised."""
        repo = self.repos.get(name)
        if repo is None:
            return SyncResult(name, error="not configured")
        release_tag = None
        if repo.mode == "release_tag" and self.latest_release is not None:
            release_tag = await self.latest_release(repo.url)
        try:
            cutoff = await self._release_cutoff(repo) if repo.mode == "release_date" else None
            result = await asyncio.to_thread(self._sync_sync, repo, release_tag, cutoff)
        except (GitError, OSError) as e:
            logger.warning("Sync of %s failed: %s", name, e)
            result = SyncResult(name, error=str(e))
        self.last_sync[name] = time.monotonic()
        self.last_result[name] = result
        if result.changed or result.cloned:
            # A new release moves the repos pinned to its date, so they're due now.
            for other in self.repos.values():
                if other.follows == name:
                    self.last_sync.pop(other.name, None)
        return result

    def due(self, now: float | None = None) -> list[str]:
        """Repos whose sync interval has passed."""
        now = time.monotonic() if now is None else now
        return [
            name for name, repo in self.repos.items()
            if name not in self.last_sync or now - self.last_sync[name] >= repo.interval_minutes * 60
        ]
