"""Scheduled and on-demand Ravenfall wiki refresher.

Syncs the wiki into a temporary directory outside the KB git repository,
fetching only the pages edited since the previous sync, swaps it into
``<kb>/wiki/`` via ``KBStore.replace_wiki`` only when the sync is complete and
not aborted, and reloads the in-memory ``WikiStore`` snapshot.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bot.ai_help.kb import KBStore
from bot.ai_help.wiki.dump import sync_wiki
from bot.ai_help.wiki.fetcher import AsyncWikiFetcher, DEFAULT_BASE, DEFAULT_USER_AGENT, WikiFetcher
from bot.ai_help.wiki.store import WikiStore

logger = logging.getLogger(__name__)


@dataclass
class WikiRefreshResult:
    """Outcome of one wiki refresh attempt.

    Attributes:
        page_count: Number of pages dumped (or currently stored after swap).
        changed_pages: Number of pages added, removed, or modified.
        commit_sha: Git commit SHA if changes were committed, else ``None``.
        aborted: True if the dump aborted early after repeated network failures.
        errors: Per-page failure records from the dump, if any.
        error: Top-level error message if the refresh failed before/during swap.
        fetched_pages: Pages downloaded this run (unchanged pages are reused).
        incremental: True when only pages edited since the last sync were fetched.
    """

    page_count: int = 0
    changed_pages: int = 0
    commit_sha: str | None = None
    aborted: bool = False
    errors: list[dict[str, str]] = field(default_factory=list)
    error: str | None = None
    fetched_pages: int = 0
    incremental: bool = False

    @property
    def ok(self) -> bool:
        """Whether the refresh succeeded completely."""
        return self.error is None and not self.aborted and not self.errors

    def describe(self) -> str:
        """Return a concise single-line summary suitable for Twitch chat."""
        if self.error:
            return f"wiki: failed ({self.error[:80]})"
        if self.aborted:
            return f"wiki: aborted after network errors ({self.page_count} pages fetched; existing wiki kept)"
        if self.errors:
            return f"wiki: incomplete ({len(self.errors)} page error(s); existing wiki kept)"
        if self.changed_pages == 0:
            return f"wiki: up to date ({self.page_count} pages)"
        sha_part = f" ({self.commit_sha[:7]})" if self.commit_sha else ""
        return f"wiki: refreshed {self.changed_pages} of {self.page_count} pages changed{sha_part}"


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _reraise_if_cancelling(exc: BaseException) -> None:
    """Raises CancelledError if this task was cancelled and `exc` replaced the cancel while unwinding."""
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError from exc


class WikiRefresher:
    """Coordinates polite wiki scraping, KB git commits, and ``WikiStore`` reloads.

    Args:
        kb: The knowledge base store that owns ``<kb>/wiki/`` and its git lock.
        store: The in-memory ``WikiStore`` to reload after each successful swap.
        base_url: Wiki origin URL.
        user_agent: ``User-Agent`` sent when fetching wiki pages.
        interval_minutes: How often the background loop refreshes the wiki.
        fetcher: Optional injected fetcher (primarily for tests).
        clock: Monotonic clock callable (replaceable in tests).
    """

    def __init__(
        self,
        kb: KBStore,
        store: WikiStore,
        *,
        base_url: str = DEFAULT_BASE,
        user_agent: str = DEFAULT_USER_AGENT,
        interval_minutes: int = 1440,
        fetcher: AsyncWikiFetcher | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.kb = kb
        self.store = store
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent
        self.interval_minutes = max(0, int(interval_minutes))
        self._fetcher = fetcher
        self.clock = clock
        self._lock = asyncio.Lock()
        self.last_refresh_mono: float | None = None
        self.last_refresh_at: str | None = None
        self.last_error: str | None = None
        self.last_commit: str | None = None
        self.last_result: WikiRefreshResult | None = None

    def due(self, now: float | None = None) -> bool:
        """Whether a scheduled refresh should run now.

        Returns ``True`` immediately on startup if ``wiki/`` is empty. If
        ``wiki/`` already has a snapshot on disk, uses its ``generated_at``
        timestamp before the first in-process refresh so restarts do not
        unnecessarily re-scrape the wiki.

        Args:
            now: Optional monotonic timestamp override.

        Returns:
            True if a refresh is due.
        """
        current = self.clock() if now is None else now
        if self.last_refresh_mono is None:
            if self.store.is_empty:
                return True
            if self.interval_minutes <= 0:
                return False
            generated = _parse_iso(self.store.generated_at)
            if generated is None:
                return True
            age_s = (datetime.now(UTC) - generated).total_seconds()
            if age_s >= self.interval_minutes * 60:
                return True
            # Seed last_refresh_mono so subsequent ticks respect the remaining interval.
            self.last_refresh_mono = current - max(0.0, age_s)
            return False
        if self.interval_minutes <= 0:
            return False
        return (current - self.last_refresh_mono) >= self.interval_minutes * 60

    async def refresh(self) -> WikiRefreshResult:
        """Run one wiki sync into a temp folder, swap into the KB if complete, and reload.

        Only pages edited since the last sync are fetched (see ``sync_wiki``);
        the run falls back to a full dump when the previous snapshot or the
        recent-changes page can't be used.

        A failed, partial, or aborted run leaves the existing ``<kb>/wiki/``
        directory and in-memory ``WikiStore`` untouched.

        Returns:
            ``WikiRefreshResult`` summarizing what happened.
        """
        async with self._lock:
            fetcher: AsyncWikiFetcher = (
                self._fetcher
                if self._fetcher is not None
                else WikiFetcher(base_url=self.base_url, user_agent=self.user_agent)
            )
            try:
                # A cancel can land while a worker thread still writes into tmp_dir, and the
                # cleanup error would then replace the CancelledError.
                with tempfile.TemporaryDirectory(prefix="ravenfall-wiki-", ignore_cleanup_errors=True) as tmp_dir:
                    staged = Path(tmp_dir) / "wiki"
                    dump_result = await sync_wiki(
                        fetcher,
                        staged,
                        previous_dir=self.kb.wiki_dir,
                        base_url=self.base_url,
                        log=logger.debug,
                    )
                    self.last_refresh_mono = self.clock()
                    if not dump_result.complete:
                        if dump_result.aborted:
                            err_msg = "aborted after repeated network failures"
                        elif dump_result.errors:
                            err_msg = f"{len(dump_result.errors)} page(s) failed"
                        else:
                            err_msg = "empty dump"
                        self.last_error = err_msg
                        result = WikiRefreshResult(
                            page_count=len(dump_result.pages),
                            fetched_pages=dump_result.fetched,
                            incremental=dump_result.incremental,
                            aborted=dump_result.aborted,
                            errors=dump_result.errors,
                        )
                        self.last_result = result
                        logger.warning("Ravenfall wiki refresh incomplete (%s); keeping existing wiki", err_msg)
                        return result

                    commit_res = await self.kb.replace_wiki(staged)
                    __ = await self.store.reload()
                    self.last_refresh_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                    self.last_error = None
                    if commit_res.commit_sha is not None:
                        self.last_commit = commit_res.commit_sha
                    result = WikiRefreshResult(
                        page_count=commit_res.page_count,
                        changed_pages=commit_res.changed_pages,
                        commit_sha=commit_res.commit_sha,
                        fetched_pages=dump_result.fetched,
                        incremental=dump_result.incremental,
                    )
                    self.last_result = result
                    logger.info("Ravenfall wiki refresh: %s", result.describe())
                    return result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _reraise_if_cancelling(exc)
                self.last_refresh_mono = self.clock()
                self.last_error = str(exc)
                result = WikiRefreshResult(error=str(exc))
                self.last_result = result
                logger.warning("Ravenfall wiki refresh failed: %s", exc, exc_info=True)
                return result

    async def status(self) -> dict[str, Any]:
        """Return wiki status fields for ``AiHelpService.status()`` and ``!aistatus``."""
        if self.last_commit is None:
            try:
                self.last_commit = await self.kb.wiki_last_commit()
            except Exception:
                logger.debug("Couldn't read wiki last commit", exc_info=True)
        return {
            "enabled": True,
            "page_count": self.store.page_count,
            "last_refresh": self.last_refresh_at or self.store.generated_at,
            "last_error": self.last_error,
            "last_commit": self.last_commit,
        }
