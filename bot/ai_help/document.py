"""Mutable in-memory Markdown draft documents with deferred publishing.

Agents (`Orchestrator`, `DataAgent`, `CodeResearcher`) write, edit, read, and
clear a session-scoped `DraftDocument` freely with zero network side effects.
The draft is published at most once per reply, right when the final reply is
ready to be sent to the user.

Where it goes depends on the service:
- On the bot's own site (`/d/<doc_id>`, see `bot/ai_help/doc_store.py`) when
  `SITE_PUBLIC_URL` is set. The site renders GitHub-flavored Markdown with
  KaTeX math, Mermaid diagrams, `chart` fences and sandboxed HTML widgets
  (`document_widget`), and publishing an edited draft again updates the same
  link in place.
- Otherwise to BorkedBin (`upload_to_bin(..., markdown=True)`), whose renderer
  is Python-Markdown (`markdown>=3.10.2`) with
  `extensions=["fenced_code", "tables", _SafeMarkdownExtension()]` and an
  80-character title limit.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from bot.ai_help.client import (
    ContextTracker,
    OpenCodeClient,
    ToolError,
    format_overflow_document,
    summarize_overflow_paste,
    summarize_overflow_reply,
)
from bot.ai_help.doc_markdown import document_sections, section_anchors
from bot.ai_help.doc_store import (
    WIDGET_DEFAULT_HEIGHT,
    WIDGET_ID_RE,
    WIDGET_LIBS,
    WIDGET_MAX_HEIGHT,
    WIDGET_MIN_HEIGHT,
    ChartSpecError,
    PublishedWidget,
    clamp_widget_height,
    normalize_libs,
    parse_chart_spec,
)
from bot.ai_help.sanitize import sanitize, split_for_chat, utf16_len
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import Tool

logger = logging.getLogger(__name__)

MAX_DOCUMENT_BYTES = 64 * 1024
MAX_WIDGETS = 5
MAX_WIDGET_HTML_BYTES = 32 * 1024
# The Markdown and every widget's HTML together.
MAX_COMBINED_BYTES = 192 * 1024
MAX_TITLE_CHARS = 80
MAX_READ_CHARS = 10_000
# Max chat reply length (including the paste URL) when a document is already published.
DOCUMENT_REPLY_MAX_CHARS = 300
# Max plain chat reply length (no drafted document) before auto-uploading to a paste.
AUTO_PASTE_MAX_CHARS = 560
# The `N: ` prefix `read` puts on each line, which a model may copy into old_text.
LINE_PREFIX_RE = re.compile(r"^\d+: ")
DOCUMENT_URL_PLACEHOLDER = "{{document_url}}"
# How many headings the `document` tool lists under `sections`.
MAX_LISTED_SECTIONS = 40

# Single braces too: models sometimes write `{document_url}`. A site document's
# link may name a section: `{{document_url#k3fa}}`.
_PLACEHOLDER_RE = re.compile(r"\{\{?\s*document_url(?:\s*#\s*([A-Za-z0-9]{1,16}))?\s*\}\}?", re.IGNORECASE)
_SENTENCE_END_RE = re.compile(r"[.!?](?:\s+|$)")
_INLINE_CODE_RE = re.compile(r"`+[^`]*`+")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HTML_TAG_RE = re.compile(
    r"</?(?:a|b|blockquote|br|code|dd|del|details|div|dl|dt|em|h[1-6]|hr|i|img|li|ol|p|pre|"
    r"s|script|span|strong|style|sub|summary|sup|table|tbody|td|th|thead|tr|u|ul)(?:\s+[^>]*)?/?>",
    re.IGNORECASE,
)
_STRIKETHROUGH_RE = re.compile(r"~~\S(?:.*?\S)?~~")
_TASK_LIST_RE = re.compile(r"^\s*[-*+]\s+\[[ xX]\]\s+")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")

BORKEDBIN_MARKDOWN_GUIDE = (
    "BorkedBin Markdown (`fenced_code` and pipe `tables` only): put a blank line before lists/tables, "
    "use 4-space nested list indentation, and format links as [label](https://...) or <https://...>. "
    "No raw HTML, ~~strikethrough~~, task lists, GitHub alerts, Mermaid, or LaTeX."
)

SITE_MARKDOWN_GUIDE = (
    "Site Markdown (GFM): supports pipe tables, ~~strikethrough~~, `- [x]` task lists, footnotes, "
    "alerts (`> [!NOTE|TIP|IMPORTANT|WARNING|CAUTION]`), collapsible `::: details Summary ... :::`, "
    "KaTeX math (`$x^2$` with no inner spaces; `$$` blocks or ```math), ```mermaid (start with diagram "
    "type; prefer `flowchart TD` over wide `LR` chains unless 3-4 short nodes, keep labels and diamonds brief, "
    "and quote labels with parentheses, e.g. `A[\"Mine (50)\"]`), ```chart JSON only "
    "(`{\"type\":\"bar|line|pie|doughnut|scatter|radar\",\"title\":\"...\",\"labels\":[...],\"datasets\":[{\"label\":\"...\",\"data\":[...],\"color\":\"#hex\"}]}` "
    "plus optional `x_label`/`y_label`/`stacked`/`height`; scatter `data` uses `[x,y]` or `{\"x\":n,\"y\":n}`), "
    "and `::widget[id]` on its own line for `document_widget`. Raw HTML renders as text; links must be http(s)://; "
    "link images instead of embedding."
)

SITE_DOCUMENT_GUIDE = (
    "Pick the simplest visual: table for comparisons, math for formulas, mermaid for flows/trees, "
    "chart for trends/shares, and a widget only when readers need interactive inputs. "
    "Later edits update the same published URL in place, and readers see what changed since their last visit. "
    "To point chat at one section, write `{{document_url#anchor}}` with an `anchor` from the document tool's "
    "`sections` (only headings have anchors)."
)

PLAYER_TERMS_GUIDE = (
    "Write game terms the way the game shows them on screen and the way chat types them, not the "
    "way the source code names them. Code often counts or names things differently from what "
    "players see: the tower, for example, numbers every part 1-60 straight through as a \"step\", "
    "while players see the floor and part (\"Floor 4, part 2\", typed `!tower 4-2`), so never say "
    "\"step 32\" — say \"4-2\". Internal numbers and names never appear in chat or documents unless "
    "the user specifically asked for code details."
)


def normalize_title(title: str | None) -> str:
    """Normalize a document title to a single line within BorkedBin's 80-char limit."""
    if not title:
        return ""
    return " ".join(str(title).split())[:MAX_TITLE_CHARS]


def resolve_document_url(
    text: str, url: str, anchors: frozenset[str] | set[str] = frozenset(),
) -> tuple[str, list[str]]:
    """Replace each `{{document_url}}` placeholder in `text` with `url`.

    A placeholder naming a section (`{{document_url#k3fa}}`) becomes
    `url#k3fa` when `k3fa` is one of `anchors`, and plain `url` otherwise.

    Args:
        text: The reply text.
        url: The published document's link.
        anchors: The section anchors the link may carry (`DraftDocument.url_anchors`).

    Returns:
        The text, and the section anchors that were dropped because the
        document has no such section.
    """
    dropped: list[str] = []

    def sub(m: re.Match[str]) -> str:
        fragment = (m.group(1) or "").lower()
        if fragment and fragment in anchors:
            return f"{url}#{fragment}"
        if fragment:
            dropped.append(fragment)
        return url

    return _PLACEHOLDER_RE.sub(sub, text), dropped


def _fill_url(
    text: str,
    url: str,
    anchors: frozenset[str] | set[str] = frozenset(),
    transcript: Transcript | None = None,
    agent: str = "agent",
) -> str:
    """`resolve_document_url`, recording any dropped section in the transcript."""
    filled, dropped = resolve_document_url(text, url, anchors)
    if dropped:
        logger.info("Dropped unknown document sections from a reply link: %s", ", ".join(dropped))
        if transcript is not None:
            transcript.event("document_anchor_missing", agent=agent, anchors=dropped)
    return filled


def strip_document_placeholder(text: str) -> str:
    """Remove any `{{document_url}}` placeholder cleanly without leaving awkward punctuation."""
    if not text or not _PLACEHOLDER_RE.search(text):
        return text
    cleaned = _PLACEHOLDER_RE.sub("", text)
    cleaned = re.sub(r"\s+([,.;!?])", r"\1", cleaned)
    cleaned = re.sub(r"\s*[:\-—–]\s*(?=$|[.!?])", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def lint_borkedbin_markdown(content: str) -> list[str]:
    """Return non-blocking warnings for Markdown constructs unsupported by BorkedBin.

    Skips fenced code blocks and inline code spans to avoid false positives.

    Args:
        content: Markdown document content.

    Returns:
        A list of short actionable warning strings (empty when clean).
    """
    if not content:
        return []
    lines = content.splitlines()
    in_fence = False
    fence_char = ""
    fence_len = 0
    has_html = False
    has_gfm_extra = False
    missing_blank_before_table = False
    missing_blank_before_list = False

    prev_kind = "blank"  # "blank" | "text" | "list" | "table" | "heading" | "quote" | "fence"
    for idx, line in enumerate(lines):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                prev_kind = "fence"
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
                prev_kind = "fence"
                continue
        if in_fence:
            continue

        stripped = line.strip()
        if not stripped:
            prev_kind = "blank"
            continue

        prose = _INLINE_CODE_RE.sub("", line)
        if not has_html and _HTML_TAG_RE.search(prose):
            has_html = True
        if not has_gfm_extra and (_STRIKETHROUGH_RE.search(prose) or _TASK_LIST_RE.match(line)):
            has_gfm_extra = True

        # Check whether this line starts a pipe table (current line has '|' and next line is separator).
        is_table_header = (
            "|" in stripped
            and idx + 1 < len(lines)
            and bool(_TABLE_SEP_RE.match(lines[idx + 1]))
        )
        if is_table_header:
            if prev_kind == "text":
                missing_blank_before_table = True
            prev_kind = "table"
            continue
        if _TABLE_SEP_RE.match(line) or (prev_kind == "table" and "|" in stripped):
            prev_kind = "table"
            continue

        if stripped.startswith("#"):
            prev_kind = "heading"
            continue
        if stripped.startswith(">"):
            prev_kind = "quote"
            continue
        if _LIST_ITEM_RE.match(line):
            if prev_kind == "text":
                missing_blank_before_list = True
            prev_kind = "list"
            continue
        if prev_kind == "list" and (line.startswith("    ") or line.startswith("\t")):
            continue

        prev_kind = "text"

    warnings: list[str] = []
    if has_html:
        warnings.append("Raw HTML tags are escaped on BorkedBin; replace them with Markdown.")
    if has_gfm_extra:
        warnings.append("BorkedBin does not render GFM strikethrough (~~) or task checkboxes (- [x]).")
    if missing_blank_before_table:
        warnings.append("Add a blank line before pipe tables so Python-Markdown renders them.")
    if missing_blank_before_list:
        warnings.append("Add a blank line before lists so Python-Markdown renders them.")
    return warnings


def markdown_guide(site_docs: bool) -> str:
    """The Markdown instructions for agent prompts: the site's or BorkedBin's.

    Args:
        site_docs: Whether documents are published on the bot's own site.

    Returns:
        The guide text, the same on every call (prompt cache stability).
    """
    if site_docs:
        return SITE_MARKDOWN_GUIDE + " " + SITE_DOCUMENT_GUIDE
    return BORKEDBIN_MARKDOWN_GUIDE


WIDGET_LINE_RE = re.compile(r"^\s*::widget\[([^\]\n]*)\]\s*$")
_WIDGET_INLINE_RE = re.compile(r"::widget\[")
_MERMAID_TYPES = frozenset({
    "graph", "flowchart", "sequenceDiagram", "classDiagram", "classDiagram-v2", "stateDiagram",
    "stateDiagram-v2", "erDiagram", "journey", "gantt", "pie", "quadrantChart", "requirementDiagram",
    "gitGraph", "C4Context", "C4Container", "C4Component", "C4Dynamic", "C4Deployment", "mindmap",
    "timeline", "zenuml", "sankey", "sankey-beta", "xychart", "xychart-beta", "block", "block-beta",
    "packet", "packet-beta", "kanban", "architecture", "architecture-beta", "radar", "radar-beta",
    "treemap", "treemap-beta",
})
# A flowchart node label in [] or {} (not quoted), to look for parentheses in.
_MERMAID_LABEL_RE = re.compile(r"\w[\[{]([^\]}\"\n]+)[\]}]")
_MERMAID_EDGE_RE = re.compile(
    r"(?:<--?>|<==>|-.->|--+>|==+>|---+|--+[ox]|--\s+[^-\n]+?\s+-->)"
)
_MERMAID_EDGE_LABEL_RE = re.compile(r"^\|[^|\n]*\|\s*")
_MERMAID_NODE_ID_RE = re.compile(r"^([A-Za-z_][\w-]*)")
_MERMAID_SKIP_KEYWORDS = frozenset({
    "subgraph", "end", "direction", "classdef", "class", "style", "linkstyle", "click",
})
_MERMAID_WIDE_LR_NODES = 6
_PADDED_MATH_RE = re.compile(r"(?<![\\$])\$ +[^$\n]*?\S +\$(?![\d$])")


def _count_flowchart_nodes(lines: list[str]) -> int:
    """Count distinct node IDs referenced in flowchart statements.

    Args:
        lines: Stripped diagram body lines after the flowchart header.

    Returns:
        Number of distinct node identifiers found.
    """
    node_ids: set[str] = set()
    for raw in lines:
        text = raw.split("%%", 1)[0].strip()
        if not text:
            continue
        for stmt in text.split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            first_word = stmt.split(maxsplit=1)[0].lower()
            if first_word in _MERMAID_SKIP_KEYWORDS:
                continue
            parts = _MERMAID_EDGE_RE.split(stmt)
            if len(parts) == 1 and not any(ch in stmt for ch in "([{"):
                continue
            for part in parts:
                cleaned = _MERMAID_EDGE_LABEL_RE.sub("", part.strip())
                for piece in cleaned.split("&"):
                    m = _MERMAID_NODE_ID_RE.match(piece.strip())
                    if m:
                        node_ids.add(m.group(1))
    return len(node_ids)


def _mermaid_warnings(body: list[str], line_no: int) -> list[str]:
    lines = [ln.strip() for ln in body]
    i = 0
    if i < len(lines) and lines[i] == "---":
        # A YAML config block before the diagram.
        i += 1
        while i < len(lines) and lines[i] != "---":
            i += 1
        i += 1
    while i < len(lines) and (not lines[i] or lines[i].startswith("%%")):
        i += 1
    if i >= len(lines):
        return [f"The mermaid diagram at line {line_no} is empty."]
    warnings: list[str] = []
    header_parts = lines[i].split()
    kind = header_parts[0]
    if kind not in _MERMAID_TYPES:
        warnings.append(
            f"The mermaid diagram at line {line_no} should start with its type (like `flowchart TD`), "
            f"not {kind!r}."
        )
    if kind in ("graph", "flowchart"):
        body_lines = lines[i + 1:]
        found_unquoted_parens = False
        for text in body_lines:
            for m in _MERMAID_LABEL_RE.finditer(text):
                label = m.group(1).strip()
                # Shape markers: [(db)], [/slant/], {{hexagon}}.
                if label.startswith("(") and label.endswith(")"):
                    label = label[1:-1]
                if "(" in label or ")" in label:
                    warnings.append(
                        f"The mermaid diagram at line {line_no} has a label with parentheses; quote it, "
                        "like A[\"Mine (level 50)\"], or the diagram won't draw."
                    )
                    found_unquoted_parens = True
                    break
            if found_unquoted_parens:
                break
        direction = header_parts[1].upper() if len(header_parts) > 1 else ""
        if direction in ("LR", "RL"):
            node_count = _count_flowchart_nodes(body_lines)
            if node_count >= _MERMAID_WIDE_LR_NODES:
                warnings.append(
                    f"The horizontal mermaid diagram at line {line_no} has {node_count} nodes and may render wide; "
                    "consider `flowchart TD` or splitting it."
                )
    return warnings


def lint_site_markdown(content: str, widget_ids: tuple[str, ...] | list[str] = ()) -> list[str]:
    """Return non-blocking warnings for site documents (`/d/<doc_id>`).

    Checks Mermaid headers and unquoted parentheses in flowchart labels, `chart`
    fence JSON, unbalanced `$$`, padded `$ x $`, `::widget[id]` lines naming no
    widget, and raw HTML in prose. Fenced code and inline code spans are skipped.

    Args:
        content: The document's Markdown.
        widget_ids: The ids of the draft's widgets.

    Returns:
        A list of short actionable warnings (empty when clean).
    """
    if not content:
        return []
    known = set(widget_ids)
    lines = content.splitlines()
    warnings: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_lang = ""
    fence_start = 0
    fence_body: list[str] = []
    has_html = False
    display_math = 0
    padded = False
    unknown_widgets: list[str] = []
    inline_widget = False

    def end_fence() -> None:
        if fence_lang == "mermaid":
            warnings.extend(_mermaid_warnings(fence_body, fence_start))
        elif fence_lang == "chart":
            try:
                __ = parse_chart_spec("\n".join(fence_body))
            except ChartSpecError as e:
                warnings.append(f"The chart at line {fence_start} won't draw ({e}); it shows as code instead.")

    for idx, line in enumerate(lines, 1):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                fence_lang = line.strip()[len(marker):].strip().split(" ")[0].lower()
                fence_start = idx
                fence_body = []
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
                end_fence()
                continue
        if in_fence:
            fence_body.append(line)
            continue
        widget = WIDGET_LINE_RE.match(line)
        if widget:
            wid = widget.group(1).strip()
            if wid not in known and wid not in unknown_widgets:
                unknown_widgets.append(wid)
            continue
        prose = _INLINE_CODE_RE.sub("", line)
        if _WIDGET_INLINE_RE.search(prose):
            inline_widget = True
        if not has_html and _HTML_TAG_RE.search(prose):
            has_html = True
        display_math += prose.count("$$")
        if not padded and _PADDED_MATH_RE.search(prose.replace("$$", "")):
            padded = True
    if in_fence:
        warnings.append(f"The code fence opened at line {fence_start} is never closed.")
        end_fence()

    if unknown_widgets:
        names = ", ".join(f"::widget[{w}]" for w in unknown_widgets)
        have = ", ".join(sorted(known)) or "none yet"
        warnings.append(f"{names} doesn't match a widget (widgets: {have}); write it with document_widget first.")
    if inline_widget:
        warnings.append("Put each ::widget[id] on a line of its own, or it shows as text.")
    if display_math % 2:
        warnings.append("There's an odd number of $$; close every display formula with a matching $$.")
    if padded:
        warnings.append("Inline math has spaces just inside its dollars ($ x $), so it shows as text; write $x$.")
    if has_html:
        warnings.append("Raw HTML is shown as text; use Markdown, or a widget for interactive parts.")
    return warnings


_WIDGET_EXTERNAL_RE = re.compile(
    r"""(?:\b(?:src|href|action|poster|data)\s*=\s*["']?\s*(?:https?:)?//)"""
    r"""|url\(\s*["']?\s*(?:https?:)?//|@import\b|\bfetch\s*\(|XMLHttpRequest|\bWebSocket\b|\bEventSource\b"""
    r"""|\bimport\s*\(|\bsendBeacon\b""",
    re.IGNORECASE,
)
_WIDGET_VIEWPORT_RE = re.compile(r"100vh|100dvh|100svh|100lvh|height\s*:\s*100%", re.IGNORECASE)
_WIDGET_DIALOG_RE = re.compile(r"\b(?:window\.)?(?:alert|confirm|prompt)\s*\(")
_WIDGET_STORAGE_RE = re.compile(r"\b(?:localStorage|sessionStorage|indexedDB|document\.cookie)\b")
_WIDGET_SHELL_RE = re.compile(r"<!doctype|<html[\s>]|<head[\s>]|<body[\s>]", re.IGNORECASE)


def lint_widget_html(html: str, libs: tuple[str, ...] | list[str] = ()) -> list[str]:
    """Return non-blocking warnings for a widget's HTML.

    Widgets run in a sandboxed frame with no network, no storage and no dialogs,
    and the frame grows to fit the content.

    Args:
        html: The widget's HTML fragment.
        libs: The libraries the widget asked for.

    Returns:
        A list of short actionable warnings (empty when clean).
    """
    if not html:
        return []
    warnings: list[str] = []
    lower = html.lower()
    if _WIDGET_EXTERNAL_RE.search(html):
        warnings.append(
            "Widgets can't load anything from the network (no fetch, external scripts, styles or images); "
            "inline everything, use data: URIs for images, and libs for Chart.js or KaTeX."
        )
    if _WIDGET_VIEWPORT_RE.search(html):
        warnings.append(
            "Don't size the page with 100vh or height: 100%: the frame grows to fit its content, so the "
            "widget keeps growing. Give elements fixed or content heights."
        )
    if _WIDGET_DIALOG_RE.search(html):
        warnings.append("alert(), confirm() and prompt() are blocked in the sandbox; show messages in the page.")
    if _WIDGET_STORAGE_RE.search(html):
        warnings.append("localStorage, sessionStorage, IndexedDB and cookies aren't available in the sandbox.")
    if lower.count("<script") > lower.count("</script>"):
        warnings.append("A <script> tag isn't closed.")
    if lower.count("<style") > lower.count("</style>"):
        warnings.append("A <style> tag isn't closed.")
    if _WIDGET_SHELL_RE.search(html):
        warnings.append("Write only the widget's content; the page shell (doctype, html, head, body) is added for you.")
    if "<form" in lower:
        warnings.append("Forms can't be submitted in the sandbox; handle input with JavaScript instead.")
    libs_set = set(libs)
    if re.search(r"\bnew\s+Chart\s*\(", html) and "chart" not in libs_set:
        warnings.append("This uses Chart.js; add \"chart\" to libs so it loads.")
    if re.search(r"\bkatex\.", html) and "katex" not in libs_set:
        warnings.append("This uses KaTeX; add \"katex\" to libs so it loads.")
    return warnings


@dataclass(frozen=True)
class DraftWidget:
    """An interactive HTML widget attached to a `DraftDocument`.

    Attributes:
        id: The widget id (`WIDGET_ID_RE`), placed with a `::widget[id]` line.
        title: A short caption shown above the frame (may be empty).
        html: The widget's HTML fragment.
        height: The frame's starting height in pixels.
        libs: The libraries it needs (from `WIDGET_LIBS`).
    """

    id: str
    title: str
    html: str
    height: int = WIDGET_DEFAULT_HEIGHT
    libs: tuple[str, ...] = ()

    def byte_size(self) -> int:
        """UTF-8 size of the widget's HTML."""
        return len(self.html.encode("utf-8"))

    def to_state(self) -> dict[str, Any]:
        """The widget as JSON-safe data."""
        return {"id": self.id, "title": self.title, "html": self.html, "height": self.height,
                "libs": list(self.libs)}

    @classmethod
    def from_state(cls, data: Any) -> DraftWidget | None:
        """A widget saved by `to_state`, or None if it isn't valid."""
        if not isinstance(data, dict):
            return None
        wid = data.get("id")
        html = data.get("html")
        if not isinstance(wid, str) or not WIDGET_ID_RE.match(wid) or not isinstance(html, str) or not html.strip():
            return None
        return cls(
            id=wid,
            title=normalize_title(data.get("title")),
            html=html,
            height=clamp_widget_height(data.get("height")),
            libs=normalize_libs(data.get("libs")),
        )

    def published(self) -> PublishedWidget:
        """The widget as the document store saves it."""
        return PublishedWidget(id=self.id, title=self.title, html=self.html, height=self.height, libs=self.libs)

    def info(self, content: str = "") -> dict[str, Any]:
        """Metadata for tool results: id, title, height, libs, bytes and whether `content` places it."""
        return {
            "id": self.id,
            "title": self.title,
            "height": self.height,
            "libs": list(self.libs),
            "bytes": self.byte_size(),
            "placed": _places_widget(content, self.id),
        }


@dataclass(frozen=True)
class DocumentPublication:
    """What one publish of a `DraftDocument` sends, captured at one moment.

    Attributes:
        title: The title to publish under.
        markdown: The Markdown.
        widgets: The widgets, in order.
        doc_id: The site document id of the earlier publish to update in place,
            or None for a new document.
        version: The draft version this captures.
    """

    title: str
    markdown: str
    widgets: tuple[DraftWidget, ...]
    doc_id: str | None
    version: int


# Publishes a document and returns `(url, site document id or None)`, or None on failure.
DocumentPublisher = Callable[[DocumentPublication], Awaitable[tuple[str, str | None] | None]]


@dataclass(frozen=True)
class DocumentSnapshot:
    """Immutable point-in-time snapshot of a `DraftDocument` for rollback."""

    title: str
    content: str
    version: int
    last_edited_by: str | None
    last_edit_token: str | None
    widgets: tuple[DraftWidget, ...] = ()


class DraftDocument:
    """Thread-safe mutable Markdown draft scoped to one session or research job.

    Besides the Markdown, a draft holds up to `MAX_WIDGETS` interactive HTML
    widgets (site documents only). `published_doc_id` is the site document id of
    the last publish, so the next one updates that page in place.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._title: str = ""
        self._content: str = ""
        self._widgets: dict[str, DraftWidget] = {}
        self._version: int = 0
        self._last_edited_by: str | None = None
        self._last_edit_token: str | None = None
        self.published_url: str | None = None
        self.published_version: int | None = None
        self.published_doc_id: str | None = None

    def to_state(self) -> dict[str, Any]:
        """The document's state as JSON-safe data, for a saved `!ask` thread."""
        with self._lock:
            return {
                "title": self._title,
                "content": self._content,
                "widgets": [w.to_state() for w in self._widgets.values()],
                "version": self._version,
                "last_edited_by": self._last_edited_by,
                "published_url": self.published_url,
                "published_version": self.published_version,
                "published_doc_id": self.published_doc_id,
            }

    @classmethod
    def from_state(cls, state: dict[str, Any] | None) -> DraftDocument:
        """Rebuild a document saved by `to_state` (an empty one for None).

        States saved before widgets existed load with no widgets.

        Args:
            state: The saved state.

        Returns:
            The restored document.
        """
        doc = cls()
        if not state:
            return doc
        doc._title = str(state.get("title") or "")
        doc._content = str(state.get("content") or "")
        for raw in state.get("widgets") or ():
            widget = DraftWidget.from_state(raw)
            if widget is not None and widget.id not in doc._widgets and len(doc._widgets) < MAX_WIDGETS:
                doc._widgets[widget.id] = widget
        doc._version = int(state.get("version") or 0)
        edited_by = state.get("last_edited_by")
        doc._last_edited_by = str(edited_by) if edited_by else None
        url = state.get("published_url")
        doc.published_url = str(url) if url else None
        published_version = state.get("published_version")
        doc.published_version = int(published_version) if isinstance(published_version, int) else None
        doc_id = state.get("published_doc_id")
        doc.published_doc_id = doc_id if isinstance(doc_id, str) and doc_id else None
        return doc

    def unchanged_since_publish(self) -> bool:
        """Whether the document was published and hasn't been edited since."""
        with self._lock:
            return self.published_url is not None and self.published_version == self._version

    def publication(self, title: str) -> DocumentPublication:
        """What publishing the document now would send.

        Args:
            title: The title to publish under.

        Returns:
            The draft's Markdown, widgets and version at this moment.
        """
        with self._lock:
            return DocumentPublication(
                title=title,
                markdown=self._content,
                widgets=tuple(self._widgets.values()),
                doc_id=self.published_doc_id,
                version=self._version,
            )

    def mark_published(self, url: str, doc_id: str | None, version: int) -> None:
        """Record a publish of `version` at `url`.

        Args:
            url: The published link.
            doc_id: The site document id, or None (a BorkedBin paste), which
                keeps the earlier id so a later publish still updates that page.
            version: The draft version that was published.
        """
        with self._lock:
            self.published_url = url
            self.published_version = version
            if doc_id:
                self.published_doc_id = doc_id

    def url_anchors(self, url: str | None) -> frozenset[str]:
        """The section anchors a link to `url` may carry (`{{document_url#k3fa}}`).

        Only the draft's own site page has them: its headings' anchors. A
        BorkedBin paste has none.
        """
        with self._lock:
            doc_id = self.published_doc_id
            content = self._content
        if not url or not doc_id or not url.rstrip("/").endswith(f"/d/{doc_id}"):
            return frozenset()
        return section_anchors(content)

    def sections(self) -> list[dict[str, Any]]:
        """The draft's headings as the site will anchor them, for tool results."""
        with self._lock:
            content = self._content
        return [{"line": s.line, "heading": s.title, "anchor": s.anchor}
                for s in document_sections(content)[:MAX_LISTED_SECTIONS]]

    @property
    def title(self) -> str:
        with self._lock:
            return self._title

    @property
    def content(self) -> str:
        with self._lock:
            return self._content

    @property
    def widgets(self) -> tuple[DraftWidget, ...]:
        """The widgets, in the order they were added."""
        with self._lock:
            return tuple(self._widgets.values())

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    @property
    def last_edited_by(self) -> str | None:
        with self._lock:
            return self._last_edited_by

    def is_empty(self) -> bool:
        """Whether the document has neither non-whitespace content nor widgets."""
        with self._lock:
            return not self._content.strip() and not self._widgets

    def byte_size(self) -> int:
        """Current UTF-8 byte length of the content and every widget's HTML."""
        with self._lock:
            return len(self._content.encode("utf-8")) + self._widget_bytes()

    def _widget_bytes(self, *, skip: str | None = None) -> int:
        return sum(w.byte_size() for w in self._widgets.values() if w.id != skip)

    def line_count(self) -> int:
        """Current number of lines in the document content."""
        with self._lock:
            return len(self._content.splitlines()) if self._content else 0

    def summary(self) -> dict[str, Any]:
        """Compact metadata summary safe to include in prompts or tool results."""
        with self._lock:
            exists = bool(self._content.strip()) or bool(self._widgets)
            out: dict[str, Any] = {
                "exists": exists,
                "title": self._title,
                "bytes": len(self._content.encode("utf-8")),
                "lines": len(self._content.splitlines()) if self._content else 0,
                "version": self._version,
                "last_edited_by": self._last_edited_by,
            }
            if self._widgets:
                out["widgets"] = list(self._widgets)
            return out

    def snapshot(self) -> DocumentSnapshot:
        """Capture the current document state for later rollback."""
        with self._lock:
            return DocumentSnapshot(
                title=self._title,
                content=self._content,
                version=self._version,
                last_edited_by=self._last_edited_by,
                last_edit_token=self._last_edit_token,
                widgets=tuple(self._widgets.values()),
            )

    def restore_if_token(self, snap: DocumentSnapshot, token: str) -> bool:
        """Restore `snap` if this document was last mutated by `token`.

        Used to roll back partial `DataAgent` edits when a lookup is cancelled by
        a user steer without clobbering unrelated concurrent edits.

        Args:
            snap: Pre-call snapshot captured before the cancellable call started.
            token: Unique edit token passed to the cancelled agent call.

        Returns:
            True if the document was rolled back, False otherwise.
        """
        with self._lock:
            if self._version == snap.version or self._last_edit_token != token:
                return False
            self._title = snap.title
            self._content = snap.content
            self._widgets = {w.id: w for w in snap.widgets}
            self._version = snap.version
            self._last_edited_by = snap.last_edited_by
            self._last_edit_token = snap.last_edit_token
            return True

    @staticmethod
    def _check_size(text: str) -> int:
        size = len(text.encode("utf-8"))
        if size > MAX_DOCUMENT_BYTES:
            raise ToolError(f"Document content is limited to {MAX_DOCUMENT_BYTES // 1024} KB (got {size} bytes)")
        return size

    @staticmethod
    def _check_combined(total: int) -> None:
        if total > MAX_COMBINED_BYTES:
            raise ToolError(
                f"The document and its widgets are limited to {MAX_COMBINED_BYTES // 1024} KB together "
                f"(this would be {total} bytes); shorten the text or a widget"
            )

    def _touch(self, agent: str | None, edit_token: str | None) -> int:
        self._version += 1
        self._last_edited_by = agent
        self._last_edit_token = edit_token
        return self._version

    def write(
        self,
        content: str,
        *,
        title: str | None = None,
        agent: str | None = None,
        edit_token: str | None = None,
    ) -> dict[str, Any]:
        """Create or replace the entire document content (and optional title)."""
        text = str(content)
        if not text.strip():
            raise ToolError("Document content cannot be empty; use action='clear' to discard the document")
        size = self._check_size(text)
        clean_title = normalize_title(title) if title is not None else None
        with self._lock:
            self._check_combined(size + self._widget_bytes())
            if clean_title is not None:
                self._title = clean_title
            self._content = text
            version = self._touch(agent, edit_token)
            out_title = self._title
            lines = len(text.splitlines())
        return {
            "status": "ok",
            "action": "write",
            "title": out_title,
            "bytes": size,
            "lines": lines,
            "version": version,
        }

    def edit(
        self,
        *,
        old_text: str | None = None,
        new_text: str | None = None,
        replace_all: bool = False,
        title: str | None = None,
        agent: str | None = None,
        edit_token: str | None = None,
    ) -> dict[str, Any]:
        """Apply an exact substring replacement and/or update the document title."""
        clean_title = normalize_title(title) if title is not None else None
        has_text_edit = old_text is not None
        if not has_text_edit and clean_title is None:
            raise ToolError("Pass old_text and new_text to edit content, or title to rename the document")
        if has_text_edit:
            old = str(old_text)
            if not old:
                raise ToolError("old_text cannot be empty")
            if new_text is None:
                raise ToolError("Pass new_text when editing content (use empty string '' to delete old_text)")
            new = str(new_text)
        else:
            old = ""
            new = ""

        with self._lock:
            if not self._content.strip():
                raise ToolError("Document is empty; use action='write' first")
            updated = self._content
            replacements = 0
            if has_text_edit:
                replacements, updated = _replace_text(
                    updated, old, new, replace_all, what="the document", read_hint="document(action='read')",
                )
                if not updated.strip():
                    raise ToolError("Edit would leave the document empty; use action='clear' to discard it")
            size = self._check_size(updated)
            self._check_combined(size + self._widget_bytes())
            if clean_title is not None:
                self._title = clean_title
            self._content = updated
            version = self._touch(agent, edit_token)
            out_title = self._title
            lines = len(updated.splitlines())
        return {
            "status": "ok",
            "action": "edit",
            "title": out_title,
            "replacements": replacements,
            "bytes": size,
            "lines": lines,
            "version": version,
        }

    def read(self, *, start_line: int | None = None, end_line: int | None = None) -> dict[str, Any]:
        """Read the current draft (optionally sliced by 1-based line numbers).

        Each line of `content` is prefixed with its line number as `N: `, like
        `src_read`. The prefixes aren't part of the document. Attached widgets
        are listed (without their HTML) under `widgets`.
        """
        with self._lock:
            if not self._content.strip() and not self._widgets:
                return {"exists": False, "title": "", "version": self._version, "bytes": 0, "total_lines": 0}
            title = self._title
            content = self._content
            version = self._version
            last_edited_by = self._last_edited_by
            widgets = tuple(self._widgets.values())

        all_lines = content.splitlines()
        total_lines = len(all_lines)
        start = max(1, int(start_line)) if start_line is not None else 1
        end = min(total_lines, int(end_line)) if end_line is not None else total_lines
        if start > total_lines:
            sliced = ""
            shown_range = f"{start}-{end}"
        elif end < start:
            raise ToolError("end_line must be >= start_line")
        else:
            sliced = number_lines(all_lines[start - 1 : end], start)
            shown_range = f"{start}-{end}"

        truncated = False
        if len(sliced) > MAX_READ_CHARS:
            sliced = sliced[:MAX_READ_CHARS] + "\n… (truncated; pass start_line/end_line to read more)"
            truncated = True

        result: dict[str, Any] = {
            "exists": True,
            "title": title,
            "version": version,
            "last_edited_by": last_edited_by,
            "bytes": len(content.encode("utf-8")),
            "total_lines": total_lines,
            "showing_lines": shown_range,
            "content": sliced,
        }
        if truncated:
            result["truncated"] = True
        if widgets:
            result["widgets"] = [w.info(content) for w in widgets]
        return result

    def clear(self, *, agent: str | None = None, edit_token: str | None = None) -> dict[str, Any]:
        """Discard the draft and its widgets so nothing is published when replying.

        The next document written after this gets a new link.
        """
        with self._lock:
            had_content = bool(self._content.strip()) or bool(self._widgets)
            self._title = ""
            self._content = ""
            self._widgets = {}
            version = self._touch(agent, edit_token)
            self.published_url = None
            self.published_version = None
            self.published_doc_id = None
        return {
            "status": "cleared",
            "action": "clear",
            "had_content": had_content,
            "version": version,
        }

    # Widgets

    @staticmethod
    def _widget_id(widget_id: Any) -> str:
        wid = str(widget_id or "").strip()
        if not WIDGET_ID_RE.match(wid):
            raise ToolError(
                "Widget id must be 1-32 characters of lowercase letters, digits, '-' or '_', "
                "starting with a letter or digit"
            )
        return wid

    @staticmethod
    def _check_widget_html(html: str) -> int:
        if not html.strip():
            raise ToolError("Widget html cannot be empty; use action='remove' to delete the widget")
        size = len(html.encode("utf-8"))
        if size > MAX_WIDGET_HTML_BYTES:
            raise ToolError(f"Widget html is limited to {MAX_WIDGET_HTML_BYTES // 1024} KB (got {size} bytes)")
        return size

    def write_widget(
        self,
        widget_id: str,
        html: str,
        *,
        title: str | None = None,
        height: int | None = None,
        libs: list[str] | None = None,
        agent: str | None = None,
        edit_token: str | None = None,
    ) -> dict[str, Any]:
        """Create a widget, or replace an existing one's HTML.

        Args:
            widget_id: The widget id.
            html: The HTML fragment.
            title: A caption (an existing widget keeps its own when None).
            height: The starting height in pixels (kept, or 360, when None).
            libs: Libraries to load (kept, or none, when None).
            agent: Who edited.
            edit_token: The cancellable call's token, for rollback.

        Returns:
            The tool result.
        """
        wid = self._widget_id(widget_id)
        text = str(html or "")
        size = self._check_widget_html(text)
        with self._lock:
            existing = self._widgets.get(wid)
            if existing is None and len(self._widgets) >= MAX_WIDGETS:
                raise ToolError(f"A document can have at most {MAX_WIDGETS} widgets; remove one first")
            self._check_combined(len(self._content.encode("utf-8")) + self._widget_bytes(skip=wid) + size)
            widget = DraftWidget(
                id=wid,
                title=normalize_title(title) if title is not None else (existing.title if existing else ""),
                html=text,
                height=clamp_widget_height(height) if height is not None else (
                    existing.height if existing else WIDGET_DEFAULT_HEIGHT),
                libs=normalize_libs(libs) if libs is not None else (existing.libs if existing else ()),
            )
            self._widgets[wid] = widget
            version = self._touch(agent, edit_token)
            info = widget.info(self._content)
        return {"status": "ok", "action": "write", **info, "created": existing is None, "version": version}

    def edit_widget(
        self,
        widget_id: str,
        *,
        old_text: str | None = None,
        new_text: str | None = None,
        replace_all: bool = False,
        title: str | None = None,
        height: int | None = None,
        libs: list[str] | None = None,
        agent: str | None = None,
        edit_token: str | None = None,
    ) -> dict[str, Any]:
        """Replace text in a widget's HTML and/or change its title, height or libs.

        Returns:
            The tool result.
        """
        wid = self._widget_id(widget_id)
        if old_text is None and title is None and height is None and libs is None:
            raise ToolError("Pass old_text and new_text to edit the html, or title, height or libs")
        if old_text is not None:
            if not str(old_text):
                raise ToolError("old_text cannot be empty")
            if new_text is None:
                raise ToolError("Pass new_text when editing html (use empty string '' to delete old_text)")
        with self._lock:
            existing = self._widgets.get(wid)
            if existing is None:
                raise ToolError(f"There's no widget {wid!r}; use action='write' to create it")
            html = existing.html
            replacements = 0
            if old_text is not None:
                replacements, html = _replace_text(
                    html, str(old_text), str(new_text), replace_all, what=f"widget {wid!r}",
                    read_hint=f"document_widget(action='read', id='{wid}')",
                )
            size = self._check_widget_html(html)
            self._check_combined(len(self._content.encode("utf-8")) + self._widget_bytes(skip=wid) + size)
            widget = DraftWidget(
                id=wid,
                title=normalize_title(title) if title is not None else existing.title,
                html=html,
                height=clamp_widget_height(height) if height is not None else existing.height,
                libs=normalize_libs(libs) if libs is not None else existing.libs,
            )
            self._widgets[wid] = widget
            version = self._touch(agent, edit_token)
            info = widget.info(self._content)
        return {"status": "ok", "action": "edit", **info, "replacements": replacements, "version": version}

    def read_widget(self, widget_id: str | None = None) -> dict[str, Any]:
        """One widget with its HTML, or the list of widgets when `widget_id` is None.

        Returns:
            The tool result.
        """
        with self._lock:
            content = self._content
            widgets = dict(self._widgets)
        if widget_id is None or not str(widget_id).strip():
            return {"widgets": [w.info(content) for w in widgets.values()], "max_widgets": MAX_WIDGETS}
        wid = self._widget_id(widget_id)
        widget = widgets.get(wid)
        if widget is None:
            raise ToolError(f"There's no widget {wid!r}. Widgets: {', '.join(widgets) or 'none'}")
        return {**widget.info(content), "html": widget.html}

    def remove_widget(
        self, widget_id: str, *, agent: str | None = None, edit_token: str | None = None,
    ) -> dict[str, Any]:
        """Delete a widget. Its `::widget[id]` line, if any, stays in the Markdown.

        Returns:
            The tool result.
        """
        wid = self._widget_id(widget_id)
        with self._lock:
            if wid not in self._widgets:
                raise ToolError(f"There's no widget {wid!r}")
            del self._widgets[wid]
            version = self._touch(agent, edit_token)
            placed = _places_widget(self._content, wid)
        out: dict[str, Any] = {"status": "removed", "action": "remove", "id": wid, "version": version}
        if placed:
            out["note"] = f"Remove the ::widget[{wid}] line from the document too."
        return out

    def adopt_widgets(
        self, widgets: tuple[DraftWidget, ...] | list[DraftWidget], *, agent: str | None = None,
    ) -> list[str]:
        """Add another draft's widgets (a finished research child's) whose ids are free.

        Widgets that would break the count or size limits are skipped.

        Args:
            widgets: The widgets to add.
            agent: Who to record as the editor.

        Returns:
            The ids added.
        """
        added: list[str] = []
        with self._lock:
            for widget in widgets:
                if widget.id in self._widgets or len(self._widgets) >= MAX_WIDGETS:
                    continue
                total = len(self._content.encode("utf-8")) + self._widget_bytes() + widget.byte_size()
                if total > MAX_COMBINED_BYTES:
                    continue
                self._widgets[widget.id] = widget
                added.append(widget.id)
            if added:
                __ = self._touch(agent, None)
        return added


def _places_widget(content: str, widget_id: str) -> bool:
    """Whether `content` has a `::widget[widget_id]` line."""
    for line in content.splitlines():
        m = WIDGET_LINE_RE.match(line)
        if m is not None and m.group(1).strip() == widget_id:
            return True
    return False


def _replace_text(
    text: str, old: str, new: str, replace_all: bool, *, what: str, read_hint: str,
) -> tuple[int, str]:
    """Replace `old` in `text` once (or every time), raising the tools' errors.

    Returns:
        `(replacements, updated text)`.
    """
    occurrences = text.count(old)
    if occurrences == 0:
        if LINE_PREFIX_RE.match(old):
            raise ToolError(
                f"old_text was not found in {what}. It starts with a line number like 'N: '; "
                "leave out the line numbers that read adds"
            )
        raise ToolError(f"old_text was not found in {what}; call {read_hint} to inspect it")
    if occurrences > 1 and not replace_all:
        raise ToolError(
            f"old_text matched {occurrences} times; include more surrounding context or pass replace_all=true"
        )
    if replace_all:
        return occurrences, text.replace(old, new)
    return 1, text.replace(old, new, 1)


def number_lines(lines: list[str], start: int = 1) -> str:
    """Join `lines` with each one prefixed `N: `, counting from `start`."""
    return "\n".join(f"{n}: {line}" for n, line in enumerate(lines, start))


def make_document_tool(
    doc: DraftDocument,
    *,
    agent: str,
    transcript: Transcript | None = None,
    edit_token: str | None = None,
    site_docs: bool = False,
) -> Tool:
    """Build the unified `document` tool bound to `doc` for one agent run.

    Args:
        doc: The session-scoped mutable draft document.
        agent: Agent name recorded as `last_edited_by` (`"orchestrator"`, `"data"`, `"researcher"`).
        transcript: Optional session transcript (reserved for future event hooks).
        edit_token: Optional per-call token enabling rollback if the call is cancelled.
        site_docs: Whether the document is published on the bot's site (GFM,
            math, Mermaid, charts, widgets) rather than BorkedBin. Decides the
            description and the Markdown checks.

    Returns:
        A `Tool` named `"document"` supporting `write`, `edit`, `read`, and `clear`.
    """
    _ = transcript  # tool calls are already logged by run_agent_loop

    def lint() -> list[str]:
        if site_docs:
            return lint_site_markdown(doc.content, [w.id for w in doc.widgets])
        return lint_borkedbin_markdown(doc.content)

    def add_sections(res: dict[str, Any]) -> None:
        # The headings' anchors, so a reply can link one section: {{document_url#anchor}}.
        if site_docs:
            sections = doc.sections()
            if sections:
                res["sections"] = sections

    async def document(
        action: str,
        title: str | None = None,
        content: str | None = None,
        old_text: str | None = None,
        new_text: str | None = None,
        replace_all: bool = False,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act == "write":
            if content is None:
                raise ToolError("action='write' requires content")
            res = doc.write(content, title=title, agent=agent, edit_token=edit_token)
            warnings = lint()
            if warnings:
                res["warnings"] = warnings
            add_sections(res)
            if site_docs and doc.published_doc_id:
                res["note"] = (
                    "Draft saved. When the final reply is sent, the published page updates in place at the "
                    f"same link. Reference it with {DOCUMENT_URL_PLACEHOLDER} in the chat reply."
                )
            else:
                res["note"] = (
                    f"Draft saved (not uploaded yet). It will be converted to a paste link when the final "
                    f"reply is sent. Reference it with {DOCUMENT_URL_PLACEHOLDER} in the chat reply."
                )
            return res
        if act == "edit":
            res = doc.edit(
                old_text=old_text,
                new_text=new_text,
                replace_all=bool(replace_all),
                title=title,
                agent=agent,
                edit_token=edit_token,
            )
            warnings = lint()
            if warnings:
                res["warnings"] = warnings
            add_sections(res)
            return res
        if act == "read":
            res = doc.read(start_line=start_line, end_line=end_line)
            if res.get("exists"):
                add_sections(res)
            return res
        if act == "clear":
            return doc.clear(agent=agent, edit_token=edit_token)
        raise ToolError(f"Unknown document action {action!r}. Use one of: write, edit, read, clear.")

    if site_docs:
        description = (
            "Write, edit, read, or clear the shared session Markdown document (tables, comparisons, "
            "formulas, diagrams, charts, guides). Stays in memory until your final reply, then publishes "
            "on the bot's site (later edits update the same URL in place). Reference it with "
            f"{DOCUMENT_URL_PLACEHOLDER} in a 1-sentence chat headline (<220 chars), or clear to discard. "
            "Supports GFM, alerts, ::: details, KaTeX, ```mermaid, ```chart JSON, and ::widget[id] lines; no raw HTML. "
            "Results list `sections` (each heading's `anchor`): to open the page at one section, write "
            "{{document_url#anchor}}."
        )
        clear_text = "clear: discard draft and widgets."
    else:
        description = (
            "Write, edit, read, or clear the shared session Markdown document (tables, comparisons, "
            "formulas, guides). Stays in memory until your final reply (at most one BorkedBin paste). "
            f"Reference it with {DOCUMENT_URL_PLACEHOLDER} in a 1-sentence chat headline (<220 chars), "
            "or clear to discard. BorkedBin flavor: fenced_code and pipe tables only, blank line before "
            "lists/tables, 4-space nested lists, no raw HTML/strikethrough/task lists."
        )
        clear_text = "clear: discard draft."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["write", "edit", "read", "clear"],
                "description": (
                    "write: create/replace full document; "
                    "edit: replace old_text with new_text (and/or rename title); "
                    "read: inspect current draft, each line prefixed with its number as 'N: ' (the prefix "
                    "is not part of the text, so leave it out of old_text); "
                    + clear_text
                ),
            },
            "title": {
                "type": "string",
                "description": f"Optional document title (max {MAX_TITLE_CHARS} chars).",
            },
            "content": {
                "type": "string",
                "description": "Markdown text for action='write' (max 64 KB total).",
            },
            "old_text": {
                "type": "string",
                "description": "Exact existing text to replace for action='edit', without read's 'N: ' line prefixes.",
            },
            "new_text": {
                "type": "string",
                "description": "Replacement text for action='edit' (use '' to delete old_text).",
            },
            "replace_all": {
                "type": "boolean",
                "description": "Replace every occurrence of old_text for action='edit' (default false).",
            },
            "start_line": {
                "type": "integer",
                "description": "Optional 1-based start line for action='read'.",
            },
            "end_line": {
                "type": "integer",
                "description": "Optional 1-based end line for action='read'.",
            },
        },
        "required": ["action"],
    }
    return Tool("document", description, parameters, document)


WIDGET_TOOL_DESCRIPTION = (
    f"Manage interactive HTML widgets in the shared document (max {MAX_WIDGETS} widgets, "
    f"{MAX_WIDGET_HTML_BYTES // 1024} KB HTML each). Use only when readers need interactive inputs "
    "(calculators, sliders, filters); place with `::widget[id]` on its own line (unplaced widgets "
    "append at the end). Pass an HTML fragment (no doctype/html/head/body) with inline <style>/<script>. "
    "Sandboxed: no network, storage, cookies, forms, dialogs, or popups (inline data; data: URIs for images). "
    "Optional `libs`: `chart` (global `Chart`), `katex` (global `katex`). Theme CSS vars: --bg, --text, "
    "--muted, --line, --hover, --field-bg, --focus, --success, --error, --chart-1..--chart-6; "
    "`rfColor('--chart-1')` resolves them for canvas/Chart.js. Frame auto-sizes: never use 100vh or height: 100%."
)


def make_widget_tool(
    doc: DraftDocument,
    *,
    agent: str,
    transcript: Transcript | None = None,
    edit_token: str | None = None,
) -> Tool:
    """Build the `document_widget` tool bound to `doc` for one agent run (site documents only).

    Args:
        doc: The session-scoped mutable draft document.
        agent: Agent name recorded as `last_edited_by`.
        transcript: Optional session transcript (tool calls are logged by the agent loop).
        edit_token: Optional per-call token enabling rollback if the call is cancelled.

    Returns:
        A `Tool` named `"document_widget"` supporting `write`, `edit`, `read`, and `remove`.
    """
    _ = transcript

    async def document_widget(
        action: str,
        id: str | None = None,
        title: str | None = None,
        html: str | None = None,
        height: int | None = None,
        libs: list[str] | None = None,
        old_text: str | None = None,
        new_text: str | None = None,
        replace_all: bool = False,
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act == "read":
            return doc.read_widget(id)
        if not id:
            raise ToolError(f"action={act!r} requires id")
        if act == "write":
            if html is None:
                raise ToolError("action='write' requires html")
            res = doc.write_widget(id, html, title=title, height=height, libs=libs, agent=agent,
                                   edit_token=edit_token)
        elif act == "edit":
            res = doc.edit_widget(id, old_text=old_text, new_text=new_text, replace_all=bool(replace_all),
                                  title=title, height=height, libs=libs, agent=agent, edit_token=edit_token)
        elif act == "remove":
            return doc.remove_widget(id, agent=agent, edit_token=edit_token)
        else:
            raise ToolError(f"Unknown document_widget action {action!r}. Use one of: write, edit, read, remove.")
        widget = next((w for w in doc.widgets if w.id == res["id"]), None)
        warnings = lint_widget_html(widget.html, widget.libs) if widget is not None else []
        if warnings:
            res["warnings"] = warnings
        if not res.get("placed"):
            res["note"] = (
                f"Add a `::widget[{res['id']}]` line where it belongs in the document, or it's shown at the end."
            )
        return res

    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["write", "edit", "read", "remove"],
                "description": (
                    "write: create a widget or replace its html; edit: replace old_text with new_text in its "
                    "html and/or change title, height or libs; read: one widget's html (with id) or the list "
                    "of widgets (without); remove: delete it."
                ),
            },
            "id": {
                "type": "string",
                "description": "Widget id: 1-32 lowercase letters, digits, '-' or '_' (like 'exp-calc').",
            },
            "title": {"type": "string", "description": "Optional caption shown above the widget."},
            "html": {
                "type": "string",
                "description": f"The widget's HTML fragment for action='write' (max {MAX_WIDGET_HTML_BYTES // 1024} KB).",
            },
            "height": {
                "type": "integer",
                "description": (
                    f"Starting height in pixels ({WIDGET_MIN_HEIGHT}-{WIDGET_MAX_HEIGHT}, default "
                    f"{WIDGET_DEFAULT_HEIGHT}); the frame then grows or shrinks to fit."
                ),
            },
            "libs": {
                "type": "array",
                "items": {"type": "string", "enum": list(WIDGET_LIBS)},
                "description": "Libraries to load before the widget's scripts.",
            },
            "old_text": {"type": "string", "description": "Exact html to replace for action='edit'."},
            "new_text": {"type": "string", "description": "Replacement for action='edit' ('' deletes old_text)."},
            "replace_all": {
                "type": "boolean",
                "description": "Replace every occurrence of old_text for action='edit' (default false).",
            },
        },
        "required": ["action"],
    }
    return Tool("document_widget", WIDGET_TOOL_DESCRIPTION, parameters, document_widget)


def make_document_tools(
    doc: DraftDocument,
    *,
    agent: str,
    transcript: Transcript | None = None,
    edit_token: str | None = None,
    site_docs: bool = False,
) -> list[Tool]:
    """The `document` tool, plus `document_widget` when documents go to the site.

    Args:
        doc: The session-scoped mutable draft document.
        agent: Agent name recorded as `last_edited_by`.
        transcript: Optional session transcript.
        edit_token: Optional per-call token enabling rollback if the call is cancelled.
        site_docs: Whether documents are published on the bot's site.

    Returns:
        The tools, `document` first.
    """
    tools = [make_document_tool(doc, agent=agent, transcript=transcript, edit_token=edit_token,
                                site_docs=site_docs)]
    if site_docs:
        tools.append(make_widget_tool(doc, agent=agent, transcript=transcript, edit_token=edit_token))
    return tools


DOCUMENT_PUBLISH_FAILED_NOTICE = "I couldn't upload the full document right now."


@dataclass(frozen=True)
class PublishedDraft:
    """Outcome of publishing (or reusing) a `DraftDocument` before chat formatting.

    Attributes:
        url: The published (or reused unchanged) document URL, or None.
        title: Normalized document title when a draft was published or reused.
        brief: Reply text with `{{document_url}}` resolved (or stripped if no URL).
        publish_failed: True when a non-empty draft failed to publish.
        reused: True when an unchanged earlier publish URL was reused.
    """

    url: str | None = None
    title: str | None = None
    brief: str = ""
    publish_failed: bool = False
    reused: bool = False


async def _upload_draft(
    *,
    doc: DraftDocument,
    paste: Callable[[str, str, bool], Awaitable[str | None]] | None,
    publish: DocumentPublisher | None,
    fallback_title: str,
    transcript: Transcript | None,
    agent: str,
    auto_overflow: bool = False,
) -> tuple[str | None, str]:
    """Upload a non-empty `DraftDocument` once, mark it published, and record transcript events.

    Args:
        doc: Non-empty draft document to publish.
        paste: Fallback BorkedBin paste uploader.
        publish: Site document publisher, or None to use `paste`.
        fallback_title: Title used when `doc.title` is empty.
        transcript: Optional session transcript.
        agent: Agent name for transcript logging.
        auto_overflow: Whether this publish came from auto-overflow recovery.

    Returns:
        `(url, title)` where `url` is None when publishing failed.
    """
    title = normalize_title(doc.title) or normalize_title(fallback_title) or "Document"
    pub = doc.publication(title)
    url: str | None = None
    doc_id: str | None = None
    try:
        if publish is not None:
            published = await publish(pub)
            if published:
                url, doc_id = published
        elif paste is not None:
            url = await paste(title, pub.markdown, True)
    except Exception:
        logger.warning("Document publish failed (%s)", agent, exc_info=True)
        url = None

    if url:
        doc.mark_published(url, doc_id, pub.version)
        if transcript is not None:
            extra: dict[str, Any] = {"auto_overflow": True} if auto_overflow else {}
            if pub.widgets:
                extra["widgets"] = len(pub.widgets)
            if doc_id and pub.doc_id == doc_id:
                extra["updated_in_place"] = True
            transcript.side_effect(
                "paste",
                title=title,
                url=url,
                bytes=doc.byte_size(),
                version=pub.version,
                edited_by=doc.last_edited_by,
                agent=agent,
                **extra,
            )
        return url, title

    if transcript is not None:
        transcript.event(
            "document_publish_failed",
            agent=agent,
            title=title,
            bytes=doc.byte_size(),
            version=pub.version,
        )
    return None, title


async def publish_draft_if_ready(
    *,
    doc: DraftDocument | None,
    reply: str,
    paste: Callable[[str, str, bool], Awaitable[str | None]] | None,
    publish: DocumentPublisher | None = None,
    fallback_title: str,
    transcript: Transcript | None = None,
    agent: str = "agent",
) -> PublishedDraft:
    """Publish a new/edited `DraftDocument` (or reuse an unchanged link) without overflow pasting.

    Used before a dedicated `ChatWriter` call so the writer receives the real
    published URL and title while an uncompressed factual brief without a draft
    never triggers premature auto-overflow.

    Args:
        doc: Session draft document, or None if unavailable.
        reply: Raw reply/brief text from the agent loop.
        paste: Fallback BorkedBin paste uploader.
        publish: Site document publisher, or None to use `paste`.
        fallback_title: Title used when `doc.title` is empty.
        transcript: Optional session transcript.
        agent: Agent name for transcript logging.

    Returns:
        A `PublishedDraft` describing any published or reused document.
    """
    text = reply or ""
    unchanged = doc is not None and not doc.is_empty() and doc.unchanged_since_publish()
    if unchanged and doc is not None:
        if doc.published_url and _PLACEHOLDER_RE.search(text):
            return PublishedDraft(
                url=doc.published_url,
                title=normalize_title(doc.title) or None,
                brief=_fill_url(text, doc.published_url, doc.url_anchors(doc.published_url), transcript, agent),
                reused=True,
            )
        return PublishedDraft(brief=strip_document_placeholder(text))

    if doc is not None and not doc.is_empty() and (paste is not None or publish is not None):
        url, title = await _upload_draft(
            doc=doc,
            paste=paste,
            publish=publish,
            fallback_title=fallback_title,
            transcript=transcript,
            agent=agent,
        )
        if url:
            brief = _fill_url(text, url, doc.url_anchors(url), transcript, agent)
            return PublishedDraft(url=url, title=title, brief=brief)
        return PublishedDraft(title=title, brief=strip_document_placeholder(text), publish_failed=True)

    return PublishedDraft(brief=strip_document_placeholder(text))


def fit_reply_with_url(
    text: str, url: str, budget: int, anchors: frozenset[str] | set[str] = frozenset(),
) -> str:
    """Ensure `text` contains `url` verbatim and fits within `budget` UTF-16 units.

    Substitutes any stray `{{document_url}}` placeholder with `url`, appends `url`
    if missing, and trims only the surrounding headline text when the combined
    message exceeds `budget` so the URL is never truncated. A trimmed reply
    keeps its first link whole, section (`url#k3fa`) included.

    Args:
        text: The reply text produced by the writer.
        url: The exact published document URL that must appear intact.
        budget: Maximum UTF-16 code units for the single chat message.
        anchors: The section anchors a placeholder may give the link.

    Returns:
        A single-message reply containing `url` verbatim.
    """
    resolved = resolve_document_url(text, url, anchors)[0].strip()
    if not resolved:
        return f"Here are the full details: {url}"
    if url not in resolved:
        resolved = f"{resolved} {url}".strip()
    if split_for_chat(resolved, budget, max_parts=1) is not None:
        return resolved
    # Preserve the URL verbatim by trimming only the headline text around it.
    link_re = re.compile(re.escape(url) + r"(?:#[a-z0-9]{4}\b)?")
    first = link_re.search(resolved)
    link = first.group(0) if first is not None else url
    headline = " ".join(link_re.sub(" ", resolved).split()).rstrip(" :-—–")
    url = link
    url_len = utf16_len(url)
    headline_budget = budget - url_len - 1
    if headline_budget <= 1 or not headline:
        return url
    best_sentence = ""
    for match in _SENTENCE_END_RE.finditer(headline):
        candidate = headline[: match.end()].strip()
        if not candidate or candidate == headline:
            continue
        fitted_parts = split_for_chat(candidate, headline_budget, max_parts=1)
        if fitted_parts is None:
            break
        best_sentence = fitted_parts[0]
    if best_sentence and utf16_len(best_sentence) >= headline_budget // 3:
        return f"{best_sentence} {url}"
    trimmed = sanitize(headline, headline_budget)
    if not trimmed:
        return url
    return f"{trimmed} {url}"


async def fit_published_reply(
    *,
    reply: str,
    url: str,
    budget: int,
    client: OpenCodeClient,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[Tool] | None,
    session_id: str | None,
    transcript: Transcript | None,
    agent: str,
    context: ContextTracker | None,
    anchors: frozenset[str] | set[str] = frozenset(),
) -> str:
    """Fit a chat reply around an already-published document `url`, condensing if oversized.

    Args:
        reply: Reply text referencing or accompanying `url`.
        url: The already-published document URL.
        anchors: The section anchors a `{{document_url#k3fa}}` placeholder may give it.
        budget: First-message UTF-16 character budget for Twitch chat.
        client: OpenCode client for condensation if the reply exceeds one message.
        model: Model id for condensation.
        messages: Conversation history ending with the agent's reply.
        tools: Conversation tool definitions (for KV cache stability).
        session_id: Session id for routing/caching.
        transcript: Optional session transcript.
        agent: Agent name for transcript logging.
        context: Conversation context tracker.

    Returns:
        A single-message reply containing `url`.
    """
    if _PLACEHOLDER_RE.search(reply):
        final_text = _fill_url(reply, url, anchors, transcript, agent)
    elif reply.strip():
        final_text = reply if url in reply else f"{reply.strip()} {url}"
    else:
        final_text = f"Here are the full details: {url}"

    doc_reply_budget = min(budget, DOCUMENT_REPLY_MAX_CHARS)
    if split_for_chat(final_text, doc_reply_budget, max_parts=1) is None:
        final_text = await summarize_overflow_reply(
            client,
            model=model,
            messages=messages,
            url=url,
            tools=tools,
            session_id=session_id,
            transcript=transcript,
            agent=agent,
            context=context,
        )
        final_text = fit_summary_with_url(final_text, url, budget, transcript)
    return final_text


def fit_summary_with_url(summary: str, url: str, budget: int, transcript: Transcript | None) -> str:
    """A model-written overflow summary fitted to one chat message around `url`.

    The model is asked for a short line but nothing measures it, and a long one would be
    cut at the end, where the link is. `fit_reply_with_url` trims the text and keeps the
    link whole; a trim is recorded as `chat_truncated` (`overflow_summary`).
    """
    fitted = fit_reply_with_url(summary, url, budget)
    if transcript is not None and split_for_chat(summary, budget, max_parts=1) is None:
        transcript.record_truncated(
            full_text=summary, sent_text=fitted, source="overflow_summary", budget=budget,
        )
    return fitted


async def _publish_draft(
    *,
    doc: DraftDocument,
    reply: str,
    paste: Callable[[str, str, bool], Awaitable[str | None]] | None,
    publish: DocumentPublisher | None = None,
    fallback_title: str,
    budget: int,
    client: OpenCodeClient,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[Tool] | None,
    session_id: str | None,
    transcript: Transcript | None,
    agent: str,
    context: ContextTracker | None,
    auto_overflow: bool = False,
) -> tuple[str, str | None]:
    """Publish a non-empty `DraftDocument` once and fit the chat reply around its URL.

    `publish` (the site) gets the whole draft, widgets and earlier document id
    included, so an earlier publish is updated in place. Without it, the
    Markdown goes to `paste` (BorkedBin).
    """
    url, _title = await _upload_draft(
        doc=doc,
        paste=paste,
        publish=publish,
        fallback_title=fallback_title,
        transcript=transcript,
        agent=agent,
        auto_overflow=auto_overflow,
    )
    if url:
        final_text = await fit_published_reply(
            reply=reply,
            url=url,
            budget=budget,
            client=client,
            model=model,
            messages=messages,
            tools=tools,
            session_id=session_id,
            transcript=transcript,
            agent=agent,
            context=context,
            anchors=doc.url_anchors(url),
        )
        return final_text, url

    stripped = strip_document_placeholder(reply)
    final_text = f"{stripped} ({DOCUMENT_PUBLISH_FAILED_NOTICE})" if stripped else DOCUMENT_PUBLISH_FAILED_NOTICE
    return final_text, None


async def finalize_document_reply(
    *,
    doc: DraftDocument | None,
    reply: str,
    paste: Callable[[str, str, bool], Awaitable[str | None]] | None,
    fallback_title: str,
    budget: int,
    client: OpenCodeClient,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[Tool] | None = None,
    session_id: str | None = None,
    transcript: Transcript | None = None,
    agent: str = "agent",
    context: ContextTracker | None = None,
    publish: DocumentPublisher | None = None,
) -> tuple[str, str | None]:
    """Publish the draft document (if non-empty) and prepare the final chat reply.

    This is called only once the agent has finished and its reply is ready to be
    sent to the user:
    - If `doc` has content and `publish` or `paste` is configured, publishes
      once (`publish` with the whole draft when given, which updates an earlier
      site publish in place; else `paste` with `markdown=True`), substitutes
      `{{document_url}}` (or appends the URL if omitted), and condenses the chat
      reply without a second upload if it exceeds one short Twitch message
      (`min(budget, DOCUMENT_REPLY_MAX_CHARS)`).
    - If `doc` was already published (an earlier turn of a resumed `!ask`) and
      hasn't changed since, nothing is uploaded again: `{{document_url}}` becomes
      the earlier link, and the link isn't appended otherwise.
    - If `doc` is empty, cleared, or unchanged and the chat reply overflows 2
      Twitch messages or exceeds `AUTO_PASTE_MAX_CHARS`, first gives the model a
      recovery turn to format the full answer into `doc` in clean Markdown before
      uploading; falls back to `summarize_overflow_paste` only if no formatted
      document is written.

    Args:
        doc: Session draft document, or None if unavailable.
        reply: Raw final chat reply returned by the agent loop.
        paste: Async callable `(title, content, markdown) -> url | None`, for
            drafts when `publish` isn't given and for overflow answers.
        fallback_title: Title used when the draft has no title (or for overflow).
        budget: First-message UTF-16 character budget for Twitch chat.
        client: OpenCode client for overflow condensation turns.
        model: Model id for overflow condensation turns.
        messages: Conversation history ending with the agent's reply.
        tools: Tool definitions from the conversation (kept unchanged to preserve
            prompt KV cache; stray tool calls are refused in Python).
        session_id: Session id for routing/caching.
        transcript: Optional session transcript.
        agent: Agent name for transcript logging.
        context: The conversation's tracker, for overflow condensation turns.
        publish: Publishes the whole draft on the site and returns
            `(url, doc_id)`, or None to use `paste`.

    Returns:
        `(final_reply, paste_url)` where `paste_url` is None if no paste was uploaded
        (or, for an unchanged earlier document, its link wasn't used).
    """
    text = reply or ""
    unchanged = doc is not None and not doc.is_empty() and doc.unchanged_since_publish()
    if unchanged and doc is not None and doc.published_url and _PLACEHOLDER_RE.search(text):
        url = doc.published_url
        return _fill_url(text, url, doc.url_anchors(url), transcript, agent), url
    if doc is not None and not doc.is_empty() and (paste is not None or publish is not None) and not unchanged:
        return await _publish_draft(
            doc=doc,
            reply=text,
            paste=paste,
            publish=publish,
            fallback_title=fallback_title,
            budget=budget,
            client=client,
            model=model,
            messages=messages,
            tools=tools,
            session_id=session_id,
            transcript=transcript,
            agent=agent,
            context=context,
        )

    cleaned = strip_document_placeholder(text)
    if (
        cleaned
        and paste is not None
        and (
            split_for_chat(cleaned, budget, max_parts=2) is None
            or utf16_len(" ".join(cleaned.split())) > AUTO_PASTE_MAX_CHARS
        )
    ):
        doc_tool = next((t for t in (tools or ()) if t.name == "document"), None)
        if doc is not None and doc_tool is not None:
            version_before = doc.version
            recovered = await format_overflow_document(
                client,
                model=model,
                messages=messages,
                doc_tool=doc_tool,
                tools=list(tools or ()),
                check_written=lambda: doc.version != version_before and not doc.is_empty(),
                session_id=session_id,
                transcript=transcript,
                agent=agent,
                context=context,
            )
            if recovered is not None and doc.version != version_before and not doc.is_empty():
                return await _publish_draft(
                    doc=doc,
                    reply=recovered,
                    paste=paste,
                    publish=publish,
                    fallback_title=fallback_title,
                    budget=budget,
                    client=client,
                    model=model,
                    messages=messages,
                    tools=tools,
                    session_id=session_id,
                    transcript=transcript,
                    agent=agent,
                    context=context,
                    auto_overflow=True,
                )
            if recovered is not None:
                tightened = strip_document_placeholder(recovered)
                if (
                    tightened
                    and split_for_chat(tightened, budget, max_parts=2) is not None
                    and utf16_len(" ".join(tightened.split())) <= AUTO_PASTE_MAX_CHARS
                ):
                    if transcript is not None:
                        transcript.event(
                            "overflow_tightened",
                            agent=agent,
                            before_chars=utf16_len(" ".join(cleaned.split())),
                            after_chars=utf16_len(" ".join(tightened.split())),
                        )
                    return tightened, None
        summary, url = await summarize_overflow_paste(
            client,
            model=model,
            messages=messages,
            full_text=cleaned,
            paste=paste,
            title=normalize_title(fallback_title) or "Answer",
            tools=tools,
            session_id=session_id,
            transcript=transcript,
            agent=agent,
            context=context,
        )
        if url:
            return fit_summary_with_url(summary, url, budget, transcript), url
    return cleaned, None
