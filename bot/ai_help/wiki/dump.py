"""Async wiki dumper: ``Special:AllPages`` -> Markdown files, ``index.md`` and ``manifest.json``.

Network fetches stay on the event loop via ``AsyncWikiFetcher``; BeautifulSoup
parsing, Markdown conversion and file writes run in worker threads via
``asyncio.to_thread`` so large pages (such as the ~340 KB ``armor.md``) never
block the loop.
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
from urllib.parse import unquote

from bot.ai_help.wiki.fetcher import AsyncWikiFetcher, FetchError
from bot.ai_help.wiki.markdown import MarkdownConverter
from bot.ai_help.wiki.parse import (
    DEFAULT_BASE,
    PageIndex,
    PageMeta,
    PageRef,
    parse_page,
    parse_page_index,
    slugify,
)

logger = logging.getLogger(__name__)

ALL_PAGES = "/wiki/Special:AllPages"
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
    """

    pages: list[DumpedPage] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    index_url: str = ""
    generated_at: str = ""
    aborted: bool = False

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
        if path.startswith("/wiki/"):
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


def _finalize_dump_sync(out_dir: Path, result: DumpResult, base_url: str) -> None:
    _write_index(out_dir, result, base_url)
    _write_manifest(out_dir, result, base_url)


async def dump_wiki(
    fetcher: AsyncWikiFetcher,
    out_dir: str | Path,
    *,
    base_url: str = DEFAULT_BASE,
    pages_filter: Iterable[str] | None = None,
    limit: int | None = None,
    log: Callable[[str], None] | None = None,
) -> DumpResult:
    """Download and convert the Ravenfall wiki into ``out_dir``.

    Args:
        fetcher: Async HTML fetcher.
        out_dir: Destination folder for Markdown pages, ``index.md`` and ``manifest.json``.
        base_url: Wiki origin URL.
        pages_filter: Optional substring filters on page title or path.
        limit: Optional maximum number of pages to dump.
        log: Optional progress logger callback.

    Returns:
        The ``DumpResult`` describing dumped pages, errors, and abort status.

    Raises:
        RuntimeError: If ``Special:AllPages`` returned no canonical pages.
    """
    emit = log or logger.debug
    base = base_url.rstrip("/")
    target_dir = Path(out_dir)
    await asyncio.to_thread(target_dir.mkdir, parents=True, exist_ok=True)

    emit("Reading the Ravenfall wiki page index (Special:AllPages) ...")
    index_html = await fetcher.get(ALL_PAGES)
    index = await asyncio.to_thread(parse_page_index, index_html, base_url=base)
    if not index.pages:
        raise RuntimeError("the page index came back empty; refusing to write a partial dump")

    refs = _select_pages(index, pages_filter, limit)
    slug_by_path = _assign_slugs(refs)

    resolver = LinkResolver(base, slug_by_path)
    resolver.add_aliases(index.aliases, slug_by_path)
    converter = MarkdownConverter(resolver)

    result = DumpResult(
        index_url=base + ALL_PAGES,
        generated_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
    )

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
                base_url=base,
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
        result.pages.append(dumped)

    result.pages.sort(key=lambda page: page.meta.title.casefold())
    await asyncio.to_thread(_finalize_dump_sync, target_dir, result, base)
    emit(f"Wiki dump finished: {len(result.pages)} pages written, {len(result.errors)} failed.")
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
        "license": "CC BY-SA 3.0",
        "complete": not result.aborted and not result.errors and bool(result.pages),
        "aborted": result.aborted,
        "page_count": len(result.pages),
        "pages": [
            {
                "title": page.meta.title,
                "slug": page.meta.slug,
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
