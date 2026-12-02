"""Read-only, in-memory Ravenfall wiki store backed by ``<kb>/wiki/``.

Loads ``manifest.json`` and its Markdown pages into an immutable ``WikiSnapshot``
that is atomically swapped under a ``threading.Lock`` on startup and after each
successful refresh. Pages are pre-split at ``##``/``###`` headings, with large
sections (such as item tables) split into row groups that repeat the table
header.

When linked to a ``KBStore``, every ``read`` and ``search`` result includes
``verified_notes``: code-verified KB notes whose ``sources`` cite
``wiki:<slug>.md`` so the agent always gives verified code notes priority over
community wiki text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from bot.ai_help.client import ToolError
from bot.ai_help.wiki.parse import slugify

if TYPE_CHECKING:
    from bot.ai_help.kb import KBStore

logger = logging.getLogger(__name__)

MAX_SECTION_CHARS = 6_000
MAX_WHOLE_PAGE_CHARS = 8_000
TARGET_INDEX_CHARS = 3_200
SNIPPET_CHARS = 240

_HEADING_RE = re.compile(r"^(#{2,3})\s+(.+?)\s*$")
_TABLE_SEP_RE = re.compile(r"^\|\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$")
_WORD_RE = re.compile(r"[a-z0-9]+")


class WikiError(ToolError):
    """A wiki lookup failed (e.g. unknown page or section)."""


@dataclass(frozen=True)
class WikiSection:
    """One addressable section (or chunk of an oversized section) of a wiki page.

    Attributes:
        id: Unique section identifier within the page (passable to ``read``).
        heading: Display heading (includes ``(part N/M)`` when split).
        base_heading: Unsplit heading text.
        anchor: Slugified anchor matching ``#anchor`` links.
        level: Heading level (``1`` for intro/overview, ``2`` for ``##``, ``3`` for ``###``).
        parent_heading: Enclosing ``##`` heading when ``level == 3``.
        content: Markdown content of this section (with repeated table headers if split).
        chars: Character length of ``content``.
        part: 1-based part number when split.
        total_parts: Total parts this heading was split into.
    """

    id: str
    heading: str
    base_heading: str
    anchor: str
    level: int
    parent_heading: str | None
    content: str
    chars: int
    part: int = 1
    total_parts: int = 1


@dataclass(frozen=True)
class WikiPage:
    """One loaded wiki page in an immutable snapshot.

    Attributes:
        slug: Filename stem (e.g. ``armor``).
        title: Canonical page title (e.g. ``Armor``).
        file: Markdown filename (e.g. ``armor.md``).
        url: Canonical wiki URL.
        categories: Wiki categories.
        aliases: Redirect titles pointing to this page.
        description: One-line summary from the manifest.
        updated: Last changed date string, if known.
        revision: Wiki revision id, if known.
        sha256: SHA-256 hex digest of the Markdown file.
        body: Markdown body without YAML front matter.
        chars: Character length of ``body``.
        sections: Pre-split sections of the page.
    """

    slug: str
    title: str
    file: str
    url: str
    categories: tuple[str, ...]
    aliases: tuple[str, ...]
    description: str
    updated: str | None
    revision: str | None
    sha256: str
    body: str
    chars: int
    sections: tuple[WikiSection, ...]


@dataclass(frozen=True)
class WikiSnapshot:
    """Immutable snapshot of all loaded wiki pages and lookup tables."""

    generated_at: str | None
    source: str | None
    complete: bool
    pages: tuple[WikiPage, ...]
    by_slug: MappingProxyType[str, WikiPage]
    lookup: MappingProxyType[str, str]
    index_text: str


EMPTY_SNAPSHOT = WikiSnapshot(
    generated_at=None,
    source=None,
    complete=False,
    pages=(),
    by_slug=MappingProxyType({}),
    lookup=MappingProxyType({}),
    index_text="_No wiki pages synced yet._",
)


def strip_front_matter(text: str) -> str:
    """Remove leading YAML front matter (``--- ... ---``) from a Markdown file.

    Args:
        text: Raw Markdown file contents.

    Returns:
        Markdown body with normalized LF line endings.
    """
    normalized = text.replace("\r\n", "\n")
    if normalized.startswith("---\n"):
        end = normalized.find("\n---", 4)
        if end != -1:
            rest = normalized[end + 4 :]
            if rest.startswith("\n"):
                rest = rest[1:]
            return rest.lstrip("\n")
    return normalized


def make_anchor(heading: str) -> str:
    """Turn a Markdown heading into a lowercase hyphenated ``#anchor`` slug.

    Args:
        heading: Heading text without leading ``#`` marks.

    Returns:
        Anchor string (e.g. ``"Auto join"`` -> ``"auto-join"``).
    """
    return re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-") or "section"


def _norm_lookup_key(text: str) -> str:
    cleaned = text.strip().casefold()
    cleaned = re.sub(r"[_:\s-]+", " ", cleaned).strip()
    return cleaned


def _split_large_section(
    heading_line: str,
    body_lines: list[str],
    max_chars: int = MAX_SECTION_CHARS,
) -> list[str]:
    """Split a single section exceeding ``max_chars`` into chunks.

    Markdown tables are split on row boundaries with their header and separator
    rows repeated in every chunk.

    Args:
        heading_line: Original ``## ...`` / ``### ...`` heading line (may be empty for intro).
        body_lines: Lines following the heading line.
        max_chars: Approximate maximum characters per chunk.

    Returns:
        One or more Markdown chunk strings.
    """
    header_prefix = [heading_line, ""] if heading_line else []
    full_lines = [*header_prefix, *body_lines]
    full_text = "\n".join(full_lines).strip()
    if len(full_text) <= max_chars:
        return [full_text]

    chunks: list[str] = []
    current: list[str] = list(header_prefix)
    current_len = sum(len(line) + 1 for line in current)
    has_body = False

    def flush() -> None:
        nonlocal current, current_len, has_body
        text = "\n".join(current).strip()
        if text:
            chunks.append(text)
        current = list(header_prefix)
        current_len = sum(len(line) + 1 for line in current)
        has_body = False

    def append_line(line: str) -> None:
        nonlocal current_len, has_body
        current.append(line)
        current_len += len(line) + 1
        if line.strip():
            has_body = True

    i = 0
    total_lines = len(body_lines)
    while i < total_lines:
        line = body_lines[i]
        # Detect GFM table: header row starting with '|' followed by separator row.
        if (
            line.lstrip().startswith("|")
            and i + 1 < total_lines
            and _TABLE_SEP_RE.match(body_lines[i + 1].strip())
        ):
            table_header = line
            table_sep = body_lines[i + 1]
            i += 2
            data_rows: list[str] = []
            while i < total_lines and body_lines[i].lstrip().startswith("|"):
                data_rows.append(body_lines[i])
                i += 1

            table_head_cost = len(table_header) + len(table_sep) + 2
            first_row_cost = (len(data_rows[0]) + 1) if data_rows else 0
            if has_body and current_len + table_head_cost + first_row_cost > max_chars:
                flush()

            append_line(table_header)
            append_line(table_sep)
            rows_in_chunk = 0
            for row in data_rows:
                row_cost = len(row) + 1
                if rows_in_chunk > 0 and current_len + row_cost > max_chars:
                    flush()
                    append_line(table_header)
                    append_line(table_sep)
                    rows_in_chunk = 0
                append_line(row)
                rows_in_chunk += 1
            continue

        line_cost = len(line) + 1
        if has_body and current_len + line_cost > max_chars:
            flush()
            if not line.strip():
                i += 1
                continue
        append_line(line)
        i += 1

    if has_body or not chunks:
        text = "\n".join(current).strip()
        if text:
            chunks.append(text)

    return chunks or [full_text]


def split_sections(body: str, max_section_chars: int = MAX_SECTION_CHARS) -> tuple[WikiSection, ...]:
    """Split a Markdown page body at ``##`` and ``###`` headings.

    Sections larger than ``max_section_chars`` are split into parts, repeating
    table headers when splitting tables.

    Args:
        body: Markdown page body (without front matter).
        max_section_chars: Target character limit per section chunk.

    Returns:
        Ordered tuple of ``WikiSection`` objects.
    """
    lines = body.replace("\r\n", "\n").splitlines()
    raw_sections: list[tuple[int, str, str, str | None, list[str]]] = []

    current_level = 1
    current_heading = "Overview"
    current_heading_line = ""
    current_parent: str | None = None
    last_h2: str | None = None
    buf: list[str] = []
    in_fence = False

    def push() -> None:
        nonlocal buf
        text_lines = list(buf)
        buf = []
        # Strip leading/trailing blank lines
        while text_lines and not text_lines[0].strip():
            __ = text_lines.pop(0)
        while text_lines and not text_lines[-1].strip():
            __ = text_lines.pop()
        if current_level == 1 and not text_lines:
            return
        raw_sections.append((current_level, current_heading, current_heading_line, current_parent, text_lines))

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            buf.append(line)
            continue
        if not in_fence:
            match = _HEADING_RE.match(line)
            if match:
                push()
                marks, heading = match.group(1), match.group(2).strip()
                level = len(marks)
                if level == 2:
                    last_h2 = heading
                    current_parent = None
                else:
                    current_parent = last_h2
                current_level = level
                current_heading = heading
                current_heading_line = line
                continue
        buf.append(line)
    push()

    sections: list[WikiSection] = []
    used_ids: set[str] = set()

    for level, heading, heading_line, parent, body_lines in raw_sections:
        anchor = make_anchor(heading)
        base_id = anchor
        counter = 2
        while base_id in used_ids:
            base_id = f"{anchor}-{counter}"
            counter += 1
        used_ids.add(base_id)

        chunks = _split_large_section(heading_line, body_lines, max_chars=max_section_chars)
        total = len(chunks)
        for idx, chunk in enumerate(chunks, start=1):
            sec_id = base_id if idx == 1 else f"{base_id}-part-{idx}"
            if idx > 1:
                used_ids.add(sec_id)
            display_heading = heading if total == 1 else f"{heading} (part {idx}/{total})"
            sections.append(
                WikiSection(
                    id=sec_id,
                    heading=display_heading,
                    base_heading=heading,
                    anchor=anchor,
                    level=level,
                    parent_heading=parent,
                    content=chunk,
                    chars=len(chunk),
                    part=idx,
                    total_parts=total,
                )
            )

    return tuple(sections)


def _truncate_words(text: str, limit: int) -> str:
    clean = re.sub(r"\s+", " ", text).strip()
    if len(clean) <= limit:
        return clean
    if limit <= 3:
        return clean[:limit]
    cut = clean[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut or clean[: limit - 1]) + "…"


def build_index_text(pages: tuple[WikiPage, ...], target_chars: int = TARGET_INDEX_CHARS) -> str:
    """Build a compact wiki index (title, aliases, one-line description) for prompts.

    Args:
        pages: Loaded wiki pages sorted by title.
        target_chars: Approximate character budget (~3 K chars for the ~50-page wiki).

    Returns:
        Compact Markdown list of wiki pages.
    """
    if not pages:
        return "_No wiki pages synced yet._"

    # Compute per-page description allowance so the whole index stays around target_chars.
    base_entries: list[tuple[str, str]] = []
    base_total = 0
    for page in pages:
        alias_part = f" (aliases: {', '.join(page.aliases[:4])})" if page.aliases else ""
        head = f"- `{page.slug}` **{page.title}**{alias_part}"
        base_entries.append((head, page.description))
        base_total += len(head) + 1

    with_desc = sum(1 for _, d in base_entries if d)
    remaining = max(0, target_chars - base_total)
    desc_cap = min(80, max(24, (remaining // with_desc) - 3)) if with_desc else 0

    lines: list[str] = []
    for head, desc in base_entries:
        if desc and desc_cap > 0:
            short = _truncate_words(desc, desc_cap)
            lines.append(f"{head} — {short}")
        else:
            lines.append(head)
    return "\n".join(lines)


def _build_snippet(content: str, words: list[str], max_chars: int = SNIPPET_CHARS) -> str:
    # Skip leading heading line so the snippet shows actual text.
    body_lines = content.splitlines()
    if body_lines and body_lines[0].startswith("#"):
        body_lines = body_lines[1:]
    flat = re.sub(r"\s+", " ", " ".join(body_lines)).strip()
    if not flat:
        flat = re.sub(r"\s+", " ", content).strip()
    if len(flat) <= max_chars:
        return flat
    lower = flat.lower()
    pos = -1
    for w in words:
        idx = lower.find(w)
        if idx != -1 and (pos == -1 or idx < pos):
            pos = idx
    if pos == -1 or pos < max_chars // 2:
        return _truncate_words(flat, max_chars)
    start = max(0, pos - max_chars // 3)
    if start > 0:
        space = flat.find(" ", start)
        if space != -1 and space < pos:
            start = space + 1
    end = start + max_chars
    snippet = flat[start:end].strip()
    if end < len(flat):
        snippet = snippet.rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
    if start > 0:
        snippet = "…" + snippet
    return snippet


def _load_snapshot_from_dir(
    wiki_dir: Path,
    *,
    max_section_chars: int = MAX_SECTION_CHARS,
) -> WikiSnapshot:
    manifest_path = wiki_dir / "manifest.json"
    if not manifest_path.is_file():
        return EMPTY_SNAPSHOT
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("Couldn't parse wiki manifest at %s", manifest_path, exc_info=True)
        return EMPTY_SNAPSHOT
    if not isinstance(raw, dict):
        return EMPTY_SNAPSHOT

    pages: list[WikiPage] = []
    for entry in raw.get("pages") or []:
        if not isinstance(entry, dict):
            continue
        slug = str(entry.get("slug") or "").strip()
        filename = str(entry.get("file") or (f"{slug}.md" if slug else "")).strip()
        if not slug or not filename:
            continue
        page_path = wiki_dir / filename
        if not page_path.is_file():
            continue
        try:
            text = page_path.read_text(encoding="utf-8")
        except OSError:
            logger.warning("Couldn't read wiki page %s", page_path, exc_info=True)
            continue
        body = strip_front_matter(text)
        sections = split_sections(body, max_section_chars=max_section_chars)
        pages.append(
            WikiPage(
                slug=slug,
                title=str(entry.get("title") or slug),
                file=filename,
                url=str(entry.get("url") or ""),
                categories=tuple(str(c) for c in (entry.get("categories") or []) if c),
                aliases=tuple(str(a) for a in (entry.get("aliases") or []) if a),
                description=str(entry.get("description") or ""),
                updated=str(entry["updated"]) if entry.get("updated") else None,
                revision=str(entry["revision"]) if entry.get("revision") else None,
                sha256=str(entry.get("sha256") or ""),
                body=body,
                chars=len(body),
                sections=sections,
            )
        )

    pages.sort(key=lambda p: p.title.casefold())
    page_tuple = tuple(pages)
    by_slug = {p.slug.casefold(): p for p in page_tuple}

    # Build lookup map: canonical slugs and titles take priority over aliases.
    lookup: dict[str, str] = {}
    for p in page_tuple:
        for key in (
            p.slug.casefold(),
            p.file.casefold(),
            p.title.casefold(),
            _norm_lookup_key(p.title),
            slugify(p.title),
        ):
            if key:
                lookup[key] = p.slug.casefold()
    for p in page_tuple:
        for alias in p.aliases:
            for key in (
                alias.casefold(),
                _norm_lookup_key(alias),
                slugify(alias),
                f"{slugify(alias)}.md",
            ):
                if key and key not in lookup:
                    lookup[key] = p.slug.casefold()

    return WikiSnapshot(
        generated_at=str(raw["generated_at"]) if raw.get("generated_at") else None,
        source=str(raw["source"]) if raw.get("source") else None,
        complete=bool(raw.get("complete")),
        pages=page_tuple,
        by_slug=MappingProxyType(by_slug),
        lookup=MappingProxyType(lookup),
        index_text=build_index_text(page_tuple),
    )


class WikiStore:
    """Read-only, thread-safe in-memory store for dumped Ravenfall wiki pages.

    Args:
        wiki_dir: Path to ``<kb>/wiki/``.
        kb: Optional ``KBStore`` used to attach code-verified notes citing wiki pages.
        max_section_chars: Section split threshold (defaults to ``MAX_SECTION_CHARS``).
        max_whole_page_chars: Pages at or below this size are returned whole by ``read``.
    """

    def __init__(
        self,
        wiki_dir: str | Path,
        *,
        kb: KBStore | None = None,
        max_section_chars: int = MAX_SECTION_CHARS,
        max_whole_page_chars: int = MAX_WHOLE_PAGE_CHARS,
    ) -> None:
        self.wiki_dir = Path(wiki_dir)
        self._kb = kb
        self.max_section_chars = max_section_chars
        self.max_whole_page_chars = max_whole_page_chars
        self._lock = threading.Lock()
        self._snapshot: WikiSnapshot = EMPTY_SNAPSHOT

    # Snapshot lifecycle

    def snapshot(self) -> WikiSnapshot:
        """Return the current immutable snapshot."""
        with self._lock:
            return self._snapshot

    def reload_sync(self) -> WikiSnapshot:
        """Reload ``manifest.json`` and pages from disk and swap the snapshot atomically."""
        snap = _load_snapshot_from_dir(self.wiki_dir, max_section_chars=self.max_section_chars)
        with self._lock:
            self._snapshot = snap
        return snap

    async def reload(self) -> WikiSnapshot:
        """Reload the wiki snapshot in a worker thread."""
        return await asyncio.to_thread(self.reload_sync)

    @property
    def page_count(self) -> int:
        """Number of pages currently loaded."""
        return len(self.snapshot().pages)

    @property
    def is_empty(self) -> bool:
        """Whether no wiki pages are loaded."""
        return not self.snapshot().pages

    @property
    def generated_at(self) -> str | None:
        """Timestamp from the loaded manifest, if any."""
        return self.snapshot().generated_at

    def index_text(self) -> str:
        """Return the compact wiki index (~3 K chars) for the orchestrator prompt."""
        return self.snapshot().index_text

    # Verified KB notes cross-reference

    def _verified_notes_by_slug(self) -> dict[str, list[dict[str, Any]]]:
        if self._kb is None:
            return {}
        by_slug: dict[str, list[dict[str, Any]]] = {}
        try:
            notes = self._kb.list_notes_sync()
        except Exception:
            logger.warning("Couldn't inspect KB notes for wiki verified_notes", exc_info=True)
            return {}
        for note in notes:
            for src in note.sources:
                norm = src.strip().replace("\\", "/")
                if not norm.lower().startswith("wiki:"):
                    continue
                target = norm[len("wiki:") :].lstrip("/").lower()
                slug = target[:-3] if target.endswith(".md") else target
                if not slug:
                    continue
                entry = {
                    "path": note.path,
                    "title": note.title,
                    "summary": note.summary,
                    "stale": note.stale,
                    "priority": (
                        "code-verified (takes priority over the wiki)"
                        if not note.stale
                        else "code-verified (marked stale; verify against code)"
                    ),
                }
                bucket = by_slug.setdefault(slug, [])
                if all(item["path"] != note.path for item in bucket):
                    bucket.append(entry)
        return by_slug

    # Resolution & querying

    def _resolve_page(self, snap: WikiSnapshot, page_ref: str) -> tuple[WikiPage, str | None]:
        raw = str(page_ref or "").strip()
        if not raw:
            raise WikiError("Pass a wiki page slug, title, or alias")
        if raw.lower().startswith("wiki:"):
            raw = raw[len("wiki:") :]
        if raw.startswith("/wiki/"):
            raw = raw[len("/wiki/") :]
        page_part, _, fragment = raw.partition("#")
        page_part = page_part.split("?", 1)[0].strip()
        anchor = fragment.strip() or None

        candidates = [
            page_part.casefold(),
            page_part[:-3].casefold() if page_part.lower().endswith(".md") else "",
            _norm_lookup_key(page_part),
            slugify(page_part),
        ]
        for key in candidates:
            if not key:
                continue
            slug = snap.lookup.get(key)
            if slug is not None:
                found = snap.by_slug.get(slug)
                if found is not None:
                    return found, anchor

        raise WikiError(f"No wiki page matching {page_ref!r}")

    def _match_section(self, page: WikiPage, section_query: str) -> tuple[WikiSection, bool]:
        """Find a matching section. Returns ``(section, matched_exact_part)``."""
        raw = str(section_query or "").strip().lstrip("#")
        if not raw:
            raise WikiError("Empty section name")
        q_lower = raw.casefold()
        q_anchor = make_anchor(raw)

        # 1. Exact id match (e.g. "mage-robes-part-2" or "auto-join")
        for sec in page.sections:
            if sec.id.casefold() == q_lower:
                return sec, sec.part > 1 or sec.total_parts == 1

        # 2. Exact display heading match (e.g. "Mage robes (part 2/4)")
        for sec in page.sections:
            if sec.heading.casefold() == q_lower:
                return sec, True

        # 3. Exact anchor or base heading match (returns part 1 if split)
        for sec in page.sections:
            if sec.anchor == q_anchor or sec.base_heading.casefold() == q_lower:
                return sec, False

        # 4. Substring match on heading or anchor
        for sec in page.sections:
            if q_lower in sec.heading.casefold() or q_anchor in sec.anchor:
                return sec, False

        available = ", ".join(s.id for s in page.sections[:20])
        raise WikiError(
            f"Section {section_query!r} not found on wiki page {page.title!r}. "
            f"Available sections: {available}"
        )

    def read_sync(self, page: str, section: str | None = None) -> dict[str, Any]:
        """Read a wiki page (or a specific section/anchor of it).

        Small pages are returned whole when ``section`` is omitted; large pages
        return an outline of headings and character sizes. Handles ``page.md#anchor``
        references as well as case-insensitive slug, title, and alias lookup.

        Args:
            page: Page slug, title, alias, or ``page.md#anchor`` link.
            section: Optional section id, heading, or anchor to read.

        Returns:
            Dictionary containing page metadata, content or outline, and
            ``verified_notes``.

        Raises:
            WikiError: If no wiki pages are loaded or the page/section is not found.
        """
        snap = self.snapshot()
        if not snap.pages:
            raise WikiError("The Ravenfall wiki has not been synced yet")

        found, fragment = self._resolve_page(snap, page)
        effective_section = section if (section is not None and str(section).strip()) else fragment
        verified = self._verified_notes_by_slug().get(found.slug.casefold(), [])

        if effective_section is None:
            if found.chars <= self.max_whole_page_chars or (
                len(found.sections) <= 1 and found.chars <= self.max_section_chars
            ):
                return {
                    "slug": found.slug,
                    "title": found.title,
                    "url": found.url,
                    "aliases": list(found.aliases),
                    "categories": list(found.categories),
                    "updated": found.updated,
                    "mode": "full",
                    "content": found.body,
                    "verified_notes": verified,
                }
            return {
                "slug": found.slug,
                "title": found.title,
                "url": found.url,
                "aliases": list(found.aliases),
                "categories": list(found.categories),
                "updated": found.updated,
                "mode": "outline",
                "total_chars": found.chars,
                "description": found.description,
                "sections": [
                    {
                        "id": s.id,
                        "heading": s.heading,
                        "anchor": s.anchor,
                        "level": s.level,
                        "chars": s.chars,
                        **({"parent": s.parent_heading} if s.parent_heading else {}),
                    }
                    for s in found.sections
                ],
                "hint": "This page is large. Call wiki_read with section set to one of the section ids or headings above.",
                "verified_notes": verified,
            }

        sec, _exact_part = self._match_section(found, effective_section)
        other_parts: list[str] = []
        if sec.total_parts > 1:
            suffix = f"-part-{sec.part}"
            base_id = sec.id[: -len(suffix)] if sec.part > 1 and sec.id.endswith(suffix) else sec.id
            other_parts = [
                s.id
                for s in found.sections
                if s.id != sec.id and (s.id == base_id or s.id.startswith(f"{base_id}-part-"))
            ]

        subsections: list[dict[str, Any]] = []
        if sec.level == 2:
            subsections = [
                {"id": s.id, "heading": s.heading, "chars": s.chars}
                for s in found.sections
                if s.level == 3 and s.parent_heading == sec.base_heading
            ]

        sec_url = f"{found.url}#{sec.anchor}" if found.url and sec.level >= 2 else found.url
        out: dict[str, Any] = {
            "slug": found.slug,
            "title": found.title,
            "url": sec_url,
            "page_url": found.url,
            "mode": "section",
            "section_id": sec.id,
            "heading": sec.heading,
            "content": sec.content,
            "verified_notes": verified,
        }
        if other_parts:
            out["other_parts"] = other_parts
        if subsections:
            out["subsections"] = subsections
        return out

    async def read(self, page: str, section: str | None = None) -> dict[str, Any]:
        """Async wrapper around ``read_sync``."""
        return await asyncio.to_thread(self.read_sync, page, section)

    def search_sync(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """Keyword search over wiki pages and sections, weighted by title/alias/heading.

        Args:
            query: Search keywords.
            limit: Maximum number of hits to return (clamped to 1..20).

        Returns:
            List of result dicts containing slug, title, section heading, snippet,
            wiki URL, score, and ``verified_notes``.
        """
        snap = self.snapshot()
        if not snap.pages:
            return []
        words = [w for w in _WORD_RE.findall(str(query or "").lower()) if len(w) >= 2]
        if not words:
            return []

        cap = max(1, min(int(limit), 20))
        q_norm = _norm_lookup_key(str(query))
        verified_by_slug = self._verified_notes_by_slug()

        scored: list[tuple[float, WikiPage, WikiSection]] = []
        for page in snap.pages:
            title_l = page.title.lower()
            slug_l = page.slug.lower()
            aliases_l = [a.lower() for a in page.aliases]
            alias_joined = " ".join(aliases_l)

            page_score = 0.0
            if q_norm and (
                _norm_lookup_key(page.title) == q_norm
                or any(_norm_lookup_key(a) == q_norm for a in page.aliases)
            ):
                page_score += 6.0
            for w in words:
                page_score += 4.0 * (w in title_l) + 3.5 * (w in alias_joined) + 3.0 * (w in slug_l)

            page_hits: list[tuple[float, WikiPage, WikiSection]] = []
            for sec in page.sections:
                heading_l = sec.base_heading.lower()
                parent_l = (sec.parent_heading or "").lower()
                content_l = sec.content.lower()
                sec_score = 0.0
                matched_words = 0
                for w in words:
                    in_title_or_alias = (w in title_l) or (w in alias_joined) or (w in slug_l)
                    in_heading = w in heading_l
                    in_parent = w in parent_l
                    count = content_l.count(w)
                    sec_score += 3.0 * in_heading + 1.5 * in_parent + 0.5 * min(count, 6)
                    if in_title_or_alias or in_heading or in_parent or count > 0:
                        matched_words += 1
                total = page_score + sec_score
                if total <= 0:
                    continue
                if matched_words == len(words) and len(words) > 1:
                    total += 2.0
                # If only the page title/alias matched and not this specific section's content,
                # prefer the Overview section slightly so we don't pick a random sub-table.
                if sec_score == 0 and sec.level == 1:
                    total += 0.5
                page_hits.append((total, page, sec))

            page_hits.sort(key=lambda item: (-item[0], item[2].part, item[2].id))
            scored.extend(page_hits[:2])

        scored.sort(key=lambda item: (-item[0], item[1].slug, item[2].id))
        out: list[dict[str, Any]] = []
        for score, page, sec in scored[:cap]:
            sec_url = f"{page.url}#{sec.anchor}" if page.url and sec.level >= 2 else page.url
            out.append(
                {
                    "slug": page.slug,
                    "title": page.title,
                    "section_id": sec.id,
                    "section": sec.heading,
                    "snippet": _build_snippet(sec.content, words),
                    "url": sec_url,
                    "score": round(score, 2),
                    "verified_notes": verified_by_slug.get(page.slug.casefold(), []),
                }
            )
        return out

    async def search(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """Async wrapper around ``search_sync``."""
        return await asyncio.to_thread(self.search_sync, query, limit)
