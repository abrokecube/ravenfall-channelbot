"""Async wiki dumper: ``Special:AllPages`` -> Markdown files, ``index.md`` and ``manifest.json``.

Network fetches stay on the event loop via ``AsyncWikiFetcher``; BeautifulSoup
parsing, Markdown conversion and file writes run in worker threads via
``asyncio.to_thread`` so large pages (such as the ~340 KB ``armor.md``) never
block the loop.

``sync_wiki`` refreshes incrementally: it reads ``Special:RecentChanges``, asks
only for the pages edited since the last sync, seeds the rest of the staged
directory from the existing snapshot, and drops pages that left
``Special:AllPages``. It falls back to the full ``dump_wiki`` walk whenever the
snapshot, the sync cursor or the recent-changes page can't be trusted.

Both also mirror the site's news posts (``/news``) as pages in the ``News``
category. There are only a handful, so each sync fetches all of them again. A
news problem never makes the dump incomplete: a post that can't be read keeps
its previous copy, and the failure is listed under ``news_errors``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from bot.ai_help.wiki.fetcher import AsyncWikiFetcher, FetchError
from bot.ai_help.wiki.markdown import MarkdownConverter
from bot.ai_help.wiki.news import NEWS_INDEX, is_news_path, parse_news_index, parse_news_post
from bot.ai_help.wiki.parse import (
    DEFAULT_BASE,
    PageIndex,
    PageMeta,
    PageRef,
    RecentChange,
    parse_page,
    parse_page_index,
    parse_recent_changes,
    slugify,
)

logger = logging.getLogger(__name__)

ALL_PAGES = "/wiki/Special:AllPages"
RECENT_CHANGES = "/wiki/Special:RecentChanges"
MAX_CONSECUTIVE_FAILURES = 3


@dataclass
class DumpedPage:
    """One converted wiki page written to disk.

    Attributes:
        meta: Extracted page metadata.
        body: Converted Markdown body (without YAML front matter).
        description: One-line description flattened from the first paragraph.
        sha256: SHA-256 hex digest of the full rendered Markdown file.
    """

    meta: PageMeta
    body: str
    description: str
    sha256: str


@dataclass
class DumpResult:
    """Outcome of a wiki dump run.

    Attributes:
        pages: Successfully dumped pages, sorted by title.
        errors: Per-page failures recorded during the run.
        index_url: Full URL of ``Special:AllPages``.
        generated_at: UTC ISO-8601 timestamp when the dump started.
        aborted: True if the run stopped early after 3 consecutive network failures.
        fetched: Pages fetched from the wiki this run (less than ``pages`` when
            the run seeded unchanged pages from the previous snapshot).
        incremental: True when only changed pages were fetched.
        removed: Wiki paths dropped because they left ``Special:AllPages``.
        changes_cursor: Newest ``Special:RecentChanges`` row at the start of
            the run, stored in the manifest as the next run's watermark.
        news_errors: News posts, or the news index, that couldn't be read. They
            don't make the dump incomplete.
    """

    pages: list[DumpedPage] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    index_url: str = ""
    generated_at: str = ""
    aborted: bool = False
    fetched: int = 0
    incremental: bool = False
    removed: list[str] = field(default_factory=list)
    changes_cursor: str | None = None
    news_errors: list[dict[str, str]] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """Whether every selected page succeeded without aborting."""
        return not self.aborted and not self.errors and bool(self.pages)


class LinkResolver:
    """Rewrite internal wiki links to local ``.md`` files and keep the rest absolute.

    Args:
        base_url: Wiki origin URL.
        slug_by_path: Canonical ``/wiki/...`` path to slug mapping.
    """

    def __init__(self, base_url: str, slug_by_path: dict[str, str]) -> None:
        self.base_url = base_url.rstrip("/")
        self.slug_by_path = slug_by_path
        self.alias_slugs: dict[str, str] = {}

    def add_aliases(self, aliases: dict[str, list[str]], slug_by_path: dict[str, str]) -> None:
        """Register redirect titles so links to aliases resolve to canonical slugs.

        Args:
            aliases: Mapping from canonical path to alias titles.
            slug_by_path: Mapping from canonical path to assigned slug.
        """
        for path, titles in aliases.items():
            slug = slug_by_path.get(path)
            if not slug:
                continue
            for title in titles:
                self.alias_slugs["/wiki/" + title.replace(" ", "_")] = slug

    def __call__(self, href: str) -> str | None:
        href = (href or "").strip()
        if not href:
            return None
        if href.startswith("#") or href.startswith(("mailto:", "tel:", "javascript:")):
            return href
        if href.startswith("//"):
            return "https:" + href

        path, _, fragment = href.partition("#")
        path = path.split("?", 1)[0]
        if path.startswith("/wiki/") or is_news_path(path):
            slug = self.slug_by_path.get(path) or self.slug_by_path.get(unquote(path))
            if slug is None:
                slug = self.alias_slugs.get(path) or self.alias_slugs.get(unquote(path))
            if slug is not None:
                return f"{slug}.md" + (f"#{fragment}" if fragment else "")
            return self.base_url + path + (f"#{fragment}" if fragment else "")

        if path.startswith("/"):
            return self.base_url + href

        return href


def _convert_and_write_sync(
    html: str,
    ref_path: str,
    *,
    base_url: str,
    aliases: list[str],
    slug: str,
    converter: MarkdownConverter,
    out_dir: Path,
) -> DumpedPage:
    meta, body_el = parse_page(
        html,
        ref_path,
        base_url=base_url,
        aliases=aliases,
    )
    meta.slug = slug
    markdown = converter.convert(body_el)
    description = describe(markdown)
    document = render_document(meta, markdown, description)
    target = out_dir / f"{slug}.md"
    __ = target.write_text(document, encoding="utf-8", newline="\n")
    return DumpedPage(
        meta=meta,
        body=markdown,
        description=description,
        sha256=hashlib.sha256(document.encode("utf-8")).hexdigest(),
    )


def _convert_and_write_news_sync(
    html: str,
    ref_path: str,
    *,
    base_url: str,
    slug: str,
    converter: MarkdownConverter,
    out_dir: Path,
) -> DumpedPage:
    meta, body_el, header = parse_news_post(html, ref_path, base_url=base_url)
    meta.slug = slug
    article = converter.convert(body_el)
    description = describe(article)
    markdown = f"*{header}*\n\n{article}" if article.strip() else f"*{header}*"
    document = render_document(meta, markdown, description)
    target = out_dir / f"{slug}.md"
    __ = target.write_text(document, encoding="utf-8", newline="\n")
    return DumpedPage(
        meta=meta,
        body=markdown,
        description=description,
        sha256=hashlib.sha256(document.encode("utf-8")).hexdigest(),
    )


def _finalize_dump_sync(out_dir: Path, result: DumpResult, base_url: str) -> None:
    _write_index(out_dir, result, base_url)
    _write_manifest(out_dir, result, base_url)


async def _fetch_index(
    fetcher: AsyncWikiFetcher,
    base_url: str,
    emit: Callable[[str], None],
) -> PageIndex:
    """Fetch and parse ``Special:AllPages``, refusing an empty index."""
    emit("Reading the Ravenfall wiki page index (Special:AllPages) ...")
    index_html = await fetcher.get(ALL_PAGES)
    index = await asyncio.to_thread(parse_page_index, index_html, base_url=base_url)
    if not index.pages:
        raise RuntimeError("the page index came back empty; refusing to write a partial dump")
    return index


async def _changes_snapshot(
    fetcher: AsyncWikiFetcher,
    emit: Callable[[str], None],
) -> tuple[str | None, list[RecentChange]]:
    """Fetch ``Special:RecentChanges``; return its newest row key and all rows.

    Any failure returns ``(None, [])`` so callers fall back to a full dump
    instead of guessing what changed.
    """
    emit("Reading the Ravenfall wiki recent changes (Special:RecentChanges) ...")
    try:
        html = await fetcher.get(RECENT_CHANGES)
    except Exception as exc:
        emit(f"    ! recent changes unavailable: {exc}")
        return None, []
    changes = await asyncio.to_thread(parse_recent_changes, html)
    if not changes:
        emit("    ! recent changes came back empty")
        return None, []
    return changes[0].key, changes


def _changes_since(changes: list[RecentChange], cursor: str) -> list[RecentChange] | None:
    """Return the rows newer than ``cursor``, or ``None`` when it isn't listed.

    The list is newest first, so everything above the cursor row happened after
    the previous sync. ``None`` means the page was trimmed past the cursor and
    the only safe option is a full dump.
    """
    newer: list[RecentChange] = []
    for change in changes:
        if change.key == cursor:
            return newer
        newer.append(change)
    return None


async def _fetch_and_write_pages(
    fetcher: AsyncWikiFetcher,
    refs: list[PageRef],
    *,
    index: PageIndex,
    base_url: str,
    slug_by_path: dict[str, str],
    converter: MarkdownConverter,
    target_dir: Path,
    result: DumpResult,
    emit: Callable[[str], None],
) -> None:
    """Fetch and convert each ref into ``target_dir``, recording failures."""
    total = len(refs)
    consecutive_failures = 0
    for number, ref in enumerate(refs, start=1):
        slug = slug_by_path[ref.path]
        emit(f"[{number}/{total}] {ref.title} -> {slug}.md")
        try:
            html = await fetcher.get(ref.path)
            dumped = await asyncio.to_thread(
                _convert_and_write_sync,
                html,
                ref.path,
                base_url=base_url,
                aliases=index.aliases.get(ref.path, []),
                slug=slug,
                converter=converter,
                out_dir=target_dir,
            )
        except Exception as exc:
            emit(f"    ! failed {ref.path}: {exc}")
            result.errors.append({"path": ref.path, "title": ref.title, "error": str(exc)})
            if isinstance(exc, FetchError) and exc.is_transient:
                consecutive_failures += 1
            else:
                consecutive_failures = 0
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                emit(
                    "    ! three network failures in a row: aborting wiki dump."
                )
                result.aborted = True
                break
            continue

        consecutive_failures = 0
        result.fetched += 1
        result.pages.append(dumped)


async def _fetch_news_index(
    fetcher: AsyncWikiFetcher,
    base_url: str,
    result: DumpResult,
    emit: Callable[[str], None],
) -> list[PageRef] | None:
    """Fetch the ``/news`` post list; ``None`` when it can't be read or lists nothing."""
    emit("Reading the Ravenfall news posts (/news) ...")
    try:
        html = await fetcher.get(NEWS_INDEX)
        refs = await asyncio.to_thread(parse_news_index, html, base_url=base_url)
    except Exception as exc:
        emit(f"    ! news index unavailable: {exc}")
        logger.warning("Ravenfall news index unavailable, keeping the previous posts: %s", exc)
        result.news_errors.append({"path": NEWS_INDEX, "title": "News", "error": str(exc)})
        return None
    if not refs:
        emit("    ! the news index listed no posts")
        logger.warning("Ravenfall news index listed no posts, keeping the previous posts")
        result.news_errors.append({"path": NEWS_INDEX, "title": "News", "error": "no posts listed"})
        return None
    return refs


def _news_refs(
    listed: list[PageRef] | None,
    previous_news: dict[str, _PreviousPage],
) -> list[PageRef]:
    """The posts to write: the listed ones, or the previous ones when the list is unavailable."""
    if listed is not None:
        return listed
    return [
        PageRef(path=page.path, title=page.meta.title, url=page.meta.url)
        for page in previous_news.values()
    ]


async def _fetch_and_write_news(
    fetcher: AsyncWikiFetcher,
    refs: list[PageRef],
    *,
    fetch: bool,
    previous_dir: Path | None,
    previous_news: dict[str, _PreviousPage],
    base_url: str,
    slug_by_path: dict[str, str],
    converter: MarkdownConverter,
    target_dir: Path,
    result: DumpResult,
    emit: Callable[[str], None],
) -> None:
    """Write each news post, falling back to its previous copy when it can't be read.

    With ``fetch`` false (the index was unavailable) every post is copied from
    the previous snapshot without asking the site.
    """
    for number, ref in enumerate(refs, start=1):
        slug = slug_by_path[ref.path]
        if fetch:
            emit(f"[news {number}/{len(refs)}] {ref.title} -> {slug}.md")
            try:
                html = await fetcher.get(ref.path)
                dumped = await asyncio.to_thread(
                    _convert_and_write_news_sync,
                    html,
                    ref.path,
                    base_url=base_url,
                    slug=slug,
                    converter=converter,
                    out_dir=target_dir,
                )
            except Exception as exc:
                emit(f"    ! failed {ref.path}: {exc}")
                logger.warning("Couldn't read Ravenfall news post %s: %s", ref.path, exc)
                result.news_errors.append({"path": ref.path, "title": ref.title, "error": str(exc)})
            else:
                result.fetched += 1
                result.pages.append(dumped)
                continue
        prev = previous_news.get(ref.path)
        if prev is not None and previous_dir is not None and prev.slug == slug:
            result.pages.extend(
                await asyncio.to_thread(_seed_previous_sync, previous_dir, target_dir, [prev])
            )


def _previous_news(previous_dir: Path | None, base_url: str) -> dict[str, _PreviousPage]:
    """News posts of the previous snapshot, standing in for ones the site can't give."""
    if previous_dir is None:
        return {}
    loaded = _load_previous_sync(previous_dir, base_url)
    if loaded is None:
        return {}
    return {path: page for path, page in loaded[0].items() if is_news_path(path)}


async def dump_wiki(
    fetcher: AsyncWikiFetcher,
    out_dir: str | Path,
    *,
    base_url: str = DEFAULT_BASE,
    pages_filter: Iterable[str] | None = None,
    limit: int | None = None,
    log: Callable[[str], None] | None = None,
    previous_dir: str | Path | None = None,
) -> DumpResult:
    """Download and convert every Ravenfall wiki page and news post into ``out_dir``.

    A filtered or limited dump leaves the news posts out.

    Args:
        fetcher: Async HTML fetcher.
        out_dir: Destination folder for Markdown pages, ``index.md`` and ``manifest.json``.
        base_url: Wiki origin URL.
        pages_filter: Optional substring filters on page title or path.
        limit: Optional maximum number of pages to dump.
        log: Optional progress logger callback.
        previous_dir: Existing dump whose news posts stand in for ones the site
            can't give this run.

    Returns:
        The ``DumpResult`` describing dumped pages, errors, and abort status.

    Raises:
        RuntimeError: If ``Special:AllPages`` returned no canonical pages.
    """
    emit = log or logger.debug
    base = base_url.rstrip("/")
    target_dir = Path(out_dir)
    await asyncio.to_thread(target_dir.mkdir, parents=True, exist_ok=True)

    filtered = pages_filter is not None or limit is not None
    # Snapshot the newest change before fetching pages, so edits made while the
    # dump runs are re-fetched by the next incremental sync rather than missed.
    cursor, _ = (None, []) if filtered else await _changes_snapshot(fetcher, emit)

    index = await _fetch_index(fetcher, base, emit)
    refs = _select_pages(index, pages_filter, limit)

    result = DumpResult(
        index_url=base + ALL_PAGES,
        generated_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
        changes_cursor=cursor,
    )

    previous_path = Path(previous_dir) if previous_dir is not None else None
    previous_news: dict[str, _PreviousPage] = {}
    listed_news: list[PageRef] | None = []
    if not filtered:
        previous_news = await asyncio.to_thread(_previous_news, previous_path, base)
        listed_news = await _fetch_news_index(fetcher, base, result, emit)
    news_refs = _news_refs(listed_news, previous_news)
    slug_by_path = _assign_slugs_incremental(refs + news_refs, previous_news)

    resolver = LinkResolver(base, slug_by_path)
    resolver.add_aliases(index.aliases, slug_by_path)
    converter = MarkdownConverter(resolver)

    await _fetch_and_write_pages(
        fetcher,
        refs,
        index=index,
        base_url=base,
        slug_by_path=slug_by_path,
        converter=converter,
        target_dir=target_dir,
        result=result,
        emit=emit,
    )
    if not result.aborted:
        await _fetch_and_write_news(
            fetcher,
            news_refs,
            fetch=listed_news is not None,
            previous_dir=previous_path,
            previous_news=previous_news,
            base_url=base,
            slug_by_path=slug_by_path,
            converter=converter,
            target_dir=target_dir,
            result=result,
            emit=emit,
        )

    result.pages.sort(key=lambda page: page.meta.title.casefold())
    await asyncio.to_thread(_finalize_dump_sync, target_dir, result, base)
    emit(f"Wiki dump finished: {len(result.pages)} pages written, {len(result.errors)} failed.")
    return result


@dataclass
class _PreviousPage:
    """One page of an existing snapshot, reused when it did not change."""

    path: str
    slug: str
    file: str
    meta: PageMeta
    description: str
    sha256: str


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if item]


def _load_previous_sync(
    previous_dir: Path,
    base_url: str,
) -> tuple[dict[str, _PreviousPage], str | None] | None:
    """Read an existing dump's ``manifest.json`` for incremental reuse.

    Returns ``None`` when the snapshot can't be trusted (missing, incomplete,
    or written by an unknown layout), which makes ``sync_wiki`` take the full
    walk instead. Pages whose file vanished are simply fetched again.
    """
    manifest_path = previous_dir / "manifest.json"
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("complete") is not True:
        return None
    entries = raw.get("pages")
    if not isinstance(entries, list) or not entries:
        return None

    base = base_url.rstrip("/")
    pages: dict[str, _PreviousPage] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        slug = str(entry.get("slug") or "").strip()
        if not slug:
            return None
        filename = str(entry.get("file") or f"{slug}.md").strip()
        path = str(entry.get("path") or "").strip()
        if not path:
            url = str(entry.get("url") or "").strip()
            if not url.startswith(base + "/wiki/"):
                return None
            path = url[len(base):]
        if not path.startswith("/wiki/") and not is_news_path(path):
            return None
        if not (previous_dir / filename).is_file():
            continue
        pages[path] = _PreviousPage(
            path=path,
            slug=slug,
            file=filename,
            meta=PageMeta(
                title=str(entry.get("title") or slug),
                slug=slug,
                path=path,
                url=str(entry.get("url") or base + path),
                categories=_str_list(entry.get("categories")),
                aliases=_str_list(entry.get("aliases")),
                updated=str(entry["updated"]) if entry.get("updated") else None,
                revid=str(entry["revision"]) if entry.get("revision") else None,
                authors=str(entry["authors"]) if entry.get("authors") else None,
            ),
            description=str(entry.get("description") or ""),
            sha256=str(entry.get("sha256") or ""),
        )

    cursor = str(raw.get("changes_cursor") or "").strip()
    return pages, (cursor or None)


def _seed_previous_sync(
    previous_dir: Path,
    out_dir: Path,
    pages: list[_PreviousPage],
) -> list[DumpedPage]:
    """Copy unchanged Markdown files into the staged dump and describe them."""
    seeded: list[DumpedPage] = []
    for page in pages:
        data = (previous_dir / page.file).read_bytes()
        __ = (out_dir / f"{page.slug}.md").write_bytes(data)
        seeded.append(
            DumpedPage(
                meta=page.meta,
                body="",
                description=page.description,
                sha256=hashlib.sha256(data).hexdigest(),
            )
        )
    return seeded


def _assign_slugs_incremental(
    refs: list[PageRef],
    previous: dict[str, _PreviousPage],
) -> dict[str, str]:
    """Reuse existing slugs and mint fresh ones only for new pages."""
    slugs: dict[str, str] = {}
    used: set[str] = set()
    for ref in refs:
        prev = previous.get(ref.path)
        if prev is not None and prev.slug not in used:
            slugs[ref.path] = prev.slug
            used.add(prev.slug)
    for ref in refs:
        if ref.path in slugs:
            continue
        base = slugify(ref.path)
        slug = base
        counter = 2
        while slug in used:
            slug = f"{base}-{counter}"
            counter += 1
        used.add(slug)
        slugs[ref.path] = slug
    return slugs


async def sync_wiki(
    fetcher: AsyncWikiFetcher,
    out_dir: str | Path,
    *,
    previous_dir: str | Path | None = None,
    base_url: str = DEFAULT_BASE,
    pages_filter: Iterable[str] | None = None,
    limit: int | None = None,
    log: Callable[[str], None] | None = None,
) -> DumpResult:
    """Refresh a wiki dump, fetching only the pages edited since the last sync.

    The previous dump is read from ``previous_dir`` and reused for unchanged
    pages; only ``Special:RecentChanges`` rows newer than the stored cursor are
    fetched, plus pages that are new, whose redirect aliases changed, or whose
    file is missing. Pages that left ``Special:AllPages`` are dropped.

    Falls back to the full ``dump_wiki`` walk when there is no usable previous
    snapshot or cursor, the recent-changes page can't be read, or it no longer
    reaches back to the cursor (a long gap or more edits than one page lists).

    Args:
        fetcher: Async HTML fetcher.
        out_dir: Empty destination folder for the staged Markdown dump.
        previous_dir: Existing complete dump to diff against (usually ``<kb>/wiki``).
        base_url: Wiki origin URL.
        pages_filter: Optional substring filters; forces a full, filtered dump.
        limit: Optional maximum number of pages; forces a full, limited dump.
        log: Optional progress logger callback.

    Returns:
        The ``DumpResult`` describing the staged dump, errors, and abort status.

    Raises:
        RuntimeError: If ``Special:AllPages`` returned no canonical pages.
    """
    emit = log or logger.debug
    if previous_dir is None or pages_filter is not None or limit is not None:
        return await dump_wiki(
            fetcher,
            out_dir,
            base_url=base_url,
            pages_filter=pages_filter,
            limit=limit,
            log=log,
        )

    previous = await asyncio.to_thread(_load_previous_sync, Path(previous_dir), base_url)
    if previous is None or previous[1] is None:
        emit("No usable previous wiki snapshot and cursor; doing a full dump.")
        return await dump_wiki(fetcher, out_dir, base_url=base_url, log=log, previous_dir=previous_dir)

    previous_pages, cursor = previous
    base = base_url.rstrip("/")
    target_dir = Path(out_dir)
    await asyncio.to_thread(target_dir.mkdir, parents=True, exist_ok=True)

    index = await _fetch_index(fetcher, base, emit)
    top_key, changes = await _changes_snapshot(fetcher, emit)
    if top_key is None:
        emit("Recent changes are unavailable; doing a full dump.")
        return await dump_wiki(fetcher, out_dir, base_url=base_url, log=log, previous_dir=previous_dir)

    newer = _changes_since(changes, cursor)
    if newer is None:
        emit("Recent changes no longer reach back to the last sync; doing a full dump.")
        return await dump_wiki(fetcher, out_dir, base_url=base_url, log=log, previous_dir=previous_dir)

    result = DumpResult(
        index_url=base + ALL_PAGES,
        generated_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
        incremental=True,
        changes_cursor=top_key,
    )
    previous_news = {path: page for path, page in previous_pages.items() if is_news_path(path)}
    listed_news = await _fetch_news_index(fetcher, base, result, emit)
    news_refs = _news_refs(listed_news, previous_news)

    refs = index.pages
    kept_paths = {ref.path for ref in refs} | {ref.path for ref in news_refs}
    changed = {change.path for change in newer}
    result.removed = sorted(path for path in previous_pages if path not in kept_paths)
    slug_by_path = _assign_slugs_incremental(refs + news_refs, previous_pages)

    def needs_fetch(ref: PageRef) -> bool:
        prev = previous_pages.get(ref.path)
        if prev is None or ref.path in changed:
            return True
        if slug_by_path[ref.path] != prev.slug:
            return True
        return _str_list(index.aliases.get(ref.path)) != prev.meta.aliases

    fetch_paths = {ref.path for ref in refs if needs_fetch(ref)}
    fetch_refs = [ref for ref in refs if ref.path in fetch_paths]
    keep_pages = [previous_pages[ref.path] for ref in refs if ref.path not in fetch_paths]

    resolver = LinkResolver(base, slug_by_path)
    resolver.add_aliases(index.aliases, slug_by_path)
    converter = MarkdownConverter(resolver)

    result.pages.extend(
        await asyncio.to_thread(_seed_previous_sync, Path(previous_dir), target_dir, keep_pages)
    )
    emit(
        f"Incremental wiki sync: {len(fetch_refs)} of {len(refs)} pages changed, "
        f"{len(result.removed)} removed."
    )
    await _fetch_and_write_pages(
        fetcher,
        fetch_refs,
        index=index,
        base_url=base,
        slug_by_path=slug_by_path,
        converter=converter,
        target_dir=target_dir,
        result=result,
        emit=emit,
    )
    if not result.aborted:
        await _fetch_and_write_news(
            fetcher,
            news_refs,
            fetch=listed_news is not None,
            previous_dir=Path(previous_dir),
            previous_news=previous_news,
            base_url=base,
            slug_by_path=slug_by_path,
            converter=converter,
            target_dir=target_dir,
            result=result,
            emit=emit,
        )

    result.pages.sort(key=lambda page: page.meta.title.casefold())
    await asyncio.to_thread(_finalize_dump_sync, target_dir, result, base)
    emit(f"Wiki sync finished: {len(result.pages)} pages, {len(result.errors)} failed.")
    return result


def _select_pages(
    index: PageIndex, pages_filter: Iterable[str] | None, limit: int | None
) -> list[PageRef]:
    refs = list(index.pages)
    if pages_filter:
        wanted = [value.casefold() for value in pages_filter]
        refs = [
            ref
            for ref in refs
            if any(
                value in ref.title.casefold() or value in ref.path.casefold()
                for value in wanted
            )
        ]
    if limit is not None:
        refs = refs[:limit]
    return refs


def _assign_slugs(refs: list[PageRef]) -> dict[str, str]:
    slugs: dict[str, str] = {}
    used: set[str] = set()
    for ref in refs:
        base = slugify(ref.path)
        slug = base
        counter = 2
        while slug in used:
            slug = f"{base}-{counter}"
            counter += 1
        used.add(slug)
        slugs[ref.path] = slug
    return slugs


def describe(markdown: str, limit: int = 180) -> str:
    """Return the first plain paragraph from Markdown, flattened for the index.

    Args:
        markdown: Converted Markdown body.
        limit: Maximum length of the description.

    Returns:
        Flattened one-line summary, or empty string if none found.
    """
    for line in markdown.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "|", ">", "-", "*", "```")):
            continue
        text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        text = text.replace("**", "").replace("*", "").replace("`", "")
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) > limit:
            text = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
        return text
    return ""


def render_document(meta: PageMeta, markdown: str, description: str) -> str:
    """Render YAML front matter and Markdown body for a dumped wiki page.

    Args:
        meta: Page metadata.
        markdown: Converted Markdown body.
        description: One-line summary description.

    Returns:
        Full Markdown file contents ending with a trailing newline.
    """
    lines = ["---"]
    lines.append(f"title: {json.dumps(meta.title, ensure_ascii=False)}")
    lines.append(f"slug: {json.dumps(meta.slug, ensure_ascii=False)}")
    lines.append(f"url: {json.dumps(meta.url, ensure_ascii=False)}")
    lines.append(f"source: {json.dumps(meta.url, ensure_ascii=False)}")
    if description:
        lines.append(f"description: {json.dumps(description, ensure_ascii=False)}")
    if meta.categories:
        lines.append(f"categories: {json.dumps(meta.categories, ensure_ascii=False)}")
    if meta.aliases:
        lines.append(f"aliases: {json.dumps(meta.aliases, ensure_ascii=False)}")
    if meta.authors:
        lines.append(f"authors: {json.dumps(meta.authors, ensure_ascii=False)}")
    if meta.updated:
        lines.append(f"updated: {json.dumps(meta.updated, ensure_ascii=False)}")
    if meta.revid:
        lines.append(f"revision: {json.dumps(meta.revid, ensure_ascii=False)}")
    lines.append(f"license: {json.dumps(meta.license, ensure_ascii=False)}")
    lines.append("---")
    lines.append("")
    lines.append(f"# {meta.title}")
    lines.append("")
    lines.append(markdown.rstrip())
    lines.append("")
    return "\n".join(lines)


def _write_index(out_dir: Path, result: DumpResult, base_url: str) -> None:
    categories: dict[str, list[DumpedPage]] = {}
    for page in result.pages:
        bucket = page.meta.categories[0] if page.meta.categories else "Uncategorised"
        categories.setdefault(bucket, []).append(page)

    lines = [
        "# Ravenfall Wiki — full text dump",
        "",
        f"- Source: <{base_url}/wiki>",
        f"- Dumped: {result.generated_at}",
        f"- Pages: {len(result.pages)}",
        f"- Complete: {'no — the run stopped early, rerun to finish' if result.aborted else 'yes'}",
        "- Content license: CC BY-SA 3.0",
        "",
        "Markdown files sit next to this index. Each has YAML front matter with its",
        "title, source URL, categories, aliases, last change date and license.",
        f"The News category holds the site's news posts (<{base_url}/news>), not wiki pages.",
        "",
    ]

    for category in sorted(categories, key=str.casefold):
        lines.append(f"## {category}")
        lines.append("")
        for page in sorted(categories[category], key=lambda item: item.meta.title.casefold()):
            description = f" — {page.description}" if page.description else ""
            lines.append(f"- [{page.meta.title}]({page.meta.slug}.md){description}")
        lines.append("")

    if result.errors:
        lines.append("## Failed pages")
        lines.append("")
        for error in result.errors:
            lines.append(f"- {error['title']} (`{error['path']}`): {error['error']}")
        lines.append("")

    __ = (out_dir / "index.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")


def _write_manifest(out_dir: Path, result: DumpResult, base_url: str) -> None:
    manifest = {
        "source": base_url + "/wiki",
        "index": result.index_url,
        "generated_at": result.generated_at,
        "changes_cursor": result.changes_cursor,
        "license": "CC BY-SA 3.0",
        "complete": not result.aborted and not result.errors and bool(result.pages),
        "aborted": result.aborted,
        "page_count": len(result.pages),
        "pages": [
            {
                "title": page.meta.title,
                "slug": page.meta.slug,
                "path": page.meta.path,
                "file": f"{page.meta.slug}.md",
                "url": page.meta.url,
                "categories": page.meta.categories,
                "aliases": page.meta.aliases,
                "authors": page.meta.authors,
                "updated": page.meta.updated,
                "revision": page.meta.revid,
                "description": page.description,
                "sha256": page.sha256,
            }
            for page in result.pages
        ],
        "errors": result.errors,
        "news_errors": result.news_errors,
    }
    __ = (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    if result.errors:
        payload = json.dumps(result.errors, ensure_ascii=False, indent=2) + "\n"
        __ = (out_dir / "_errors.json").write_text(payload, encoding="utf-8", newline="\n")
    else:
        stale = out_dir / "_errors.json"
        if stale.exists():
            stale.unlink()
