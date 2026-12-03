"""Parsing helpers for the Ravenfall wiki HTML."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import unquote

from bs4 import BeautifulSoup, Tag

DEFAULT_BASE = "https://www.ravenfall.stream"
LICENSE = "CC BY-SA 3.0"
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}")


@dataclass
class PageRef:
    """Reference to one wiki page from ``Special:AllPages``.

    Attributes:
        path: Root-relative wiki path, e.g. ``/wiki/Armor``.
        title: Display title of the page.
        url: Full URL of the page.
    """

    path: str
    title: str
    url: str


@dataclass
class PageIndex:
    """Parsed page list and redirect aliases from ``Special:AllPages``.

    Attributes:
        pages: Canonical wiki pages in index order.
        aliases: Mapping from canonical page path to its redirect alias titles.
    """

    pages: list[PageRef] = field(default_factory=list)
    aliases: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class RecentChange:
    """One edit row from ``Special:RecentChanges``.

    Attributes:
        timestamp: UTC timestamp as shown by the wiki (``YYYY-MM-DD HH:MM``).
        path: Root-relative wiki path, e.g. ``/wiki/Armor``.
        title: Page title as linked in the row.
        diff: Revision diff identifier from the row's ``Changes`` link, if any.
    """

    timestamp: str
    path: str
    title: str
    diff: str | None = None

    @property
    def key(self) -> str:
        """Stable row identity, used as the incremental sync watermark."""
        return f"{self.timestamp}|{self.path}|{self.diff or ''}"


@dataclass
class PageMeta:
    """Metadata extracted from a Ravenfall wiki page.

    Attributes:
        title: Canonical page title.
        slug: Local Markdown filename stem (without ``.md``).
        path: Root-relative wiki path.
        url: Full wiki URL.
        categories: Wiki category names from the page footer.
        aliases: Redirect titles pointing to this page.
        updated: Last changed date string (``YYYY-MM-DD``), if present.
        revid: Revision identifier from ``oldid=``, if present.
        authors: Author attribution string, if present.
        license: Content license string.
    """

    title: str
    slug: str
    path: str
    url: str
    categories: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    updated: str | None = None
    revid: str | None = None
    authors: str | None = None
    license: str = LICENSE


def slugify(path: str) -> str:
    """Turn a wiki path like ``/wiki/Category:Items`` into ``category-items``.

    Args:
        path: Wiki URL path or title string (query/fragment are stripped).

    Returns:
        A lowercase filename-safe slug.
    """
    name = unquote(path.split("?", 1)[0].split("#", 1)[0])
    if name.startswith("/wiki/"):
        name = name[len("/wiki/") :]
    name = name.replace("_", " ").replace(":", " ")
    name = re.sub(r"[^\w\s.-]", " ", name, flags=re.UNICODE)
    name = re.sub(r"[\s.]+", "-", name.strip().lower())
    return name.strip("-") or "page"


def parse_page_index(html: str, base_url: str = DEFAULT_BASE) -> PageIndex:
    """Parse ``Special:AllPages`` HTML into canonical pages and aliases.

    ``li`` without an ``is-old`` class is a canonical page; ``li.is-old`` is an
    alias/redirect pointing at the canonical page.

    Args:
        html: Raw HTML of ``/wiki/Special:AllPages``.
        base_url: Wiki origin URL used to build absolute page URLs.

    Returns:
        The parsed ``PageIndex``.
    """
    base = base_url.rstrip("/")
    soup = BeautifulSoup(html, "html.parser")
    index = PageIndex()
    seen: set[str] = set()

    for item in soup.select("ul.rf-wiki__allpages li"):
        link = item.find("a")
        if link is None:
            continue
        raw_href = link.get("href")
        href = (raw_href if isinstance(raw_href, str) else "").strip()
        if not href.startswith("/wiki/") or href.startswith("/wiki/Special:"):
            continue
        path = href.split("#", 1)[0]
        title = link.get_text(" ", strip=True)
        raw_classes = item.get("class") or []
        classes = raw_classes if isinstance(raw_classes, list) else [str(raw_classes)]
        if "is-old" in classes:
            bucket = index.aliases.setdefault(path, [])
            if title and title not in bucket:
                bucket.append(title)
        elif path not in seen:
            seen.add(path)
            index.pages.append(PageRef(path=path, title=title, url=base + path))

    return index


def parse_recent_changes(html: str) -> list[RecentChange]:
    """Parse ``Special:RecentChanges`` rows into changes, newest first.

    The table is the wiki's own theme (``table.rf-wiki__history``), not vanilla
    MediaWiki, and there is no API. Rows for non-article paths (``Special:``,
    uploads, ...) are dropped; the ``Special:AllPages`` index decides what
    actually exists.

    Args:
        html: Raw HTML of ``/wiki/Special:RecentChanges``.

    Returns:
        Recent changes in the order the wiki served them (newest first).
    """
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select("table.rf-wiki__history tbody tr") or soup.select("table.rf-wiki__history tr")
    changes: list[RecentChange] = []
    for row in rows:
        cells = row.find_all("td")
        if len(cells) < 2:
            continue
        timestamp = cells[0].get_text(" ", strip=True)
        if not _TIMESTAMP_RE.match(timestamp):
            continue
        link = cells[1].find("a")
        if link is None:
            continue
        raw_href = link.get("href")
        href = (raw_href if isinstance(raw_href, str) else "").strip()
        if not href.startswith("/wiki/") or href.startswith("/wiki/Special:"):
            continue
        path = href.split("#", 1)[0].split("?", 1)[0]
        diff = None
        for anchor in row.select('a[href*="diff="]'):
            match = re.search(r"[?&]diff=([0-9A-Za-z-]+)", str(anchor.get("href") or ""))
            if match:
                diff = match.group(1)
                break
        changes.append(
            RecentChange(
                timestamp=timestamp,
                path=path,
                title=link.get_text(" ", strip=True),
                diff=diff,
            )
        )
    return changes


def parse_page(
    html: str,
    path: str,
    *,
    base_url: str = DEFAULT_BASE,
    aliases: list[str] | None = None,
) -> tuple[PageMeta, Tag]:
    """Extract page metadata and return the article element for conversion.

    Args:
        html: Raw HTML of a wiki page.
        path: Root-relative wiki path (e.g. ``/wiki/Armor``).
        base_url: Wiki origin URL.
        aliases: Known redirect titles for this page.

    Returns:
        A tuple of ``(PageMeta, article Tag)``.

    Raises:
        ValueError: If the HTML does not contain ``main.rf-wiki__main`` or
            ``article.rf-wiki__body``.
    """
    base = base_url.rstrip("/")
    soup = BeautifulSoup(html, "html.parser")
    main = soup.select_one("main.rf-wiki__main")
    if main is None:
        raise ValueError(f"{path}: no wiki main element (not a wiki page?)")

    body = main.select_one("article.rf-wiki__body")
    if body is None:
        raise ValueError(f"{path}: no article body")

    title_el = main.select_one("h1.rf-wiki__title")
    title = title_el.get_text(" ", strip=True) if title_el is not None else slugify(path)

    url = base + path
    meta = PageMeta(
        title=title,
        slug=slugify(path),
        path=path,
        url=url,
        aliases=list(dict.fromkeys(aliases or [])),
    )

    foot = main.select_one(".rf-wiki__foot")
    if foot is not None:
        meta.categories = _unique(
            a.get_text(" ", strip=True)
            for a in foot.select(".rf-wiki__chips a")
            if a.get_text(strip=True)
        )
        foot_text = foot.get_text(" ", strip=True)

        match = re.search(r"Last changed (\d{4}-\d{2}-\d{2})", foot_text)
        if match:
            meta.updated = match.group(1)

        match = re.search(r"Written by (.+?)\.\s", foot_text)
        if match:
            authors = match.group(1).strip()
            authors = re.sub(r"\s*\(first on the .*?\)$", "", authors).strip()
            meta.authors = authors or None

    revid = _revision_id(main)
    if revid:
        meta.revid = revid

    return meta, body


def _revision_id(main: Tag) -> str | None:
    for link in main.select('a[href*="oldid="]'):
        raw_href = link.get("href")
        href = raw_href if isinstance(raw_href, str) else ""
        match = re.search(r"oldid=([0-9A-Za-z-]+)", href)
        if match:
            return match.group(1)
    return None


def _unique(values: Iterable[str]) -> list[str]:
    seen: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.append(value)
    return seen
