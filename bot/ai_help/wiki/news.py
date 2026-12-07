"""Parsing for the news posts on ravenfall.stream (``/news`` and ``/news/<slug>``).

The site's news page lists every published post (release notes, notices,
problems) with a link to each. The wiki sync mirrors them as extra pages in the
``News`` category, so ``wiki_search`` and ``wiki_read`` find them next to the
wiki articles. A post page is server-rendered: its title is the hero ``h1`` and
its body ``article.rf-md``, which starts with a meta line (kind, published date,
effective date) and ends with a by-line (author, last update).
"""

from __future__ import annotations

import re
from datetime import datetime

from bs4 import BeautifulSoup, Tag

from bot.ai_help.wiki.parse import DEFAULT_BASE, PageMeta, PageRef, slugify

NEWS_INDEX = "/news"
NEWS_PREFIX = "/news/"
NEWS_CATEGORY = "News"
NEWS_LICENSE = "ravenfall.stream news post"

_DATE_RE = re.compile(r"\b(\d{1,2} [A-Z][a-z]+ \d{4})\b")


def is_news_path(path: str) -> bool:
    """Whether ``path`` is one news post (``/news/<slug>``), not the index."""
    return path.startswith(NEWS_PREFIX) and len(path) > len(NEWS_PREFIX)


def _iso_date(text: str) -> str | None:
    """Turn the site's ``6 December 2026`` into ``2026-12-06``."""
    match = _DATE_RE.search(text or "")
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%d %B %Y").date().isoformat()
    except ValueError:
        return None


def parse_news_index(html: str, base_url: str = DEFAULT_BASE) -> list[PageRef]:
    """Parse ``/news`` into one ``PageRef`` per published post, newest first.

    Args:
        html: Raw HTML of ``/news``.
        base_url: Site origin used to build absolute post URLs.

    Returns:
        The posts in the order the site lists them.
    """
    base = base_url.rstrip("/")
    soup = BeautifulSoup(html, "html.parser")
    refs: list[PageRef] = []
    seen: set[str] = set()
    for link in soup.select("article.rf-post .rf-post__title a"):
        raw_href = link.get("href")
        href = (raw_href if isinstance(raw_href, str) else "").strip()
        path = href.split("#", 1)[0].split("?", 1)[0]
        if not is_news_path(path) or path in seen:
            continue
        seen.add(path)
        refs.append(PageRef(path=path, title=link.get_text(" ", strip=True), url=base + path))
    return refs


def parse_news_post(
    html: str,
    path: str,
    *,
    base_url: str = DEFAULT_BASE,
) -> tuple[PageMeta, Tag, str]:
    """Extract a news post's metadata, its body element, and a one-line header.

    The meta line and the by-line are removed from the returned body; what they
    say comes back in the header line (kind, dates, author) and in ``PageMeta``.

    Args:
        html: Raw HTML of ``/news/<slug>``.
        path: Root-relative post path.
        base_url: Site origin.

    Returns:
        ``(PageMeta, article Tag, header line)``.

    Raises:
        ValueError: If the page has no post body (a missing or renamed post).
    """
    base = base_url.rstrip("/")
    soup = BeautifulSoup(html, "html.parser")
    body = soup.select_one("article.rf-md")
    if body is None:
        raise ValueError(f"{path}: no news post body (missing or renamed post?)")

    title_el = soup.select_one(".hero-text h1")
    title = title_el.get_text(" ", strip=True) if title_el is not None else slugify(path)

    kind = None
    published = None
    effective = None
    meta_el = body.select_one(".rf-post__meta")
    if meta_el is not None:
        badge = meta_el.select_one(".rf-badge")
        kind = badge.get_text(" ", strip=True) if badge is not None else None
        when = meta_el.select_one(".rf-post__when")
        if when is not None:
            effective = when.get_text(" ", strip=True)
            __ = when.extract()
        for span in meta_el.find_all("span", recursive=False):
            if span is badge:
                continue
            published = _iso_date(span.get_text(" ", strip=True)) or published
        __ = meta_el.extract()

    author = None
    updated = None
    by_el = body.select_one(".rf-post__by")
    if by_el is not None:
        by_text = by_el.get_text(" ", strip=True)
        author, _, rest = by_text.partition(", updated ")
        author = author.strip() or None
        updated = _iso_date(rest) if rest else None
        __ = by_el.extract()

    parts = [f"News post ({kind})" if kind else "News post"]
    if published:
        parts.append(f"published {published}")
    if updated:
        parts.append(f"updated {updated}")
    if effective:
        effective = re.sub(r"\s+", " ", effective)
        parts.append(effective[0].lower() + effective[1:])
    header = ", ".join(parts) + "."

    meta = PageMeta(
        title=title,
        slug=slugify(path),
        path=path,
        url=base + path,
        categories=[NEWS_CATEGORY],
        updated=updated or published,
        authors=author,
        license=NEWS_LICENSE,
    )
    return meta, body, header
