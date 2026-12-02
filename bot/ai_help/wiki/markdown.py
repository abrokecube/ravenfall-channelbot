"""HTML to Markdown conversion for Ravenfall wiki pages.

The wiki renders clean semantic HTML inside ``<article class="rf-wiki__body">``.
This module converts that article into Markdown aimed at a text knowledge base:

* headings, paragraphs, lists, code, quotes and tables are preserved;
* item tables become GitHub-flavoured Markdown tables;
* decorative icons (item pictures, ingredient mini-pictures) are dropped, while
  captions are kept as plain text;
* links to other wiki pages are rewritten to the local ``.md`` filenames.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from bs4 import NavigableString, PageElement, Tag

LinkResolver = Callable[[str], str | None]

SKIP_TAGS = {"script", "style", "noscript", "template"}
SKIP_CLASSES = {"rf-wiki__toc"}
BLOCK_TAGS = {
    "p",
    "div",
    "dl",
    "table",
    "pre",
    "blockquote",
    "figure",
    "ul",
    "ol",
    "details",
    "section",
    "hr",
}


def _escape_text(text: str) -> str:
    """Escape only characters that would change Markdown structure."""
    return text.replace("\\", "\\\\").replace("`", "\\`")


def _escape_table_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", "<br>")


def _link_text(text: str) -> str:
    return text.replace("[", "\\[").replace("]", "\\]")


class MarkdownConverter:
    """Convert a Ravenfall wiki article element to Markdown.

    Args:
        resolve_link: Optional callback mapping an HTML ``href`` to a rewritten
            Markdown target (or ``None`` to drop the link wrapper).
    """

    def __init__(self, resolve_link: LinkResolver | None = None) -> None:
        self.resolve_link: LinkResolver = resolve_link or (lambda href: href or None)

    def convert(self, body: Tag) -> str:
        """Convert an article ``Tag`` into cleaned Markdown text.

        Args:
            body: The ``<article class="rf-wiki__body">`` element.

        Returns:
            Cleaned Markdown ending with a single newline.
        """
        raw = self._blocks(body)
        return self._clean(raw)

    # Blocks

    def _blocks(self, parent: Tag) -> str:
        return "".join(self._block(child) for child in parent.children)

    def _block(self, node: PageElement) -> str:
        if isinstance(node, NavigableString):
            text = self._text(node).strip()
            return text + "\n\n" if text else ""
        if not isinstance(node, Tag):
            return ""
        name = node.name
        classes = _classes(node)
        if name in SKIP_TAGS or classes & SKIP_CLASSES:
            return ""

        if re.fullmatch(r"h[1-6]", name):
            level = min(6, int(name[1]))
            text = self._inline_children(node).strip()
            return f"{'#' * level} {text}\n\n" if text else ""

        if name == "p":
            text = self._inline_children(node).strip()
            return text + "\n\n" if text else ""

        if name in ("ul", "ol"):
            return self._list(node) + "\n\n"

        if name == "blockquote":
            inner = self._blocks(node).strip()
            quoted = "\n".join("> " + line if line else ">" for line in inner.splitlines())
            return quoted + "\n\n"

        if name == "pre":
            code = node.get_text().strip("\n")
            return f"```\n{code}\n```\n\n"

        if name == "table":
            return self._table(node) + "\n\n"

        if name == "dl":
            return self._dl(node) + "\n\n"

        if name == "hr":
            return "---\n\n"

        if name == "details":
            summary = node.find("summary")
            title = self._inline_children(summary).strip() if isinstance(summary, Tag) else ""
            rest = "".join(
                self._block(child) for child in node.children if child is not summary
            )
            return (f"**{title}**\n\n" if title else "") + rest

        if name == "div" and "rf-wikiitem" in classes:
            return self._item_card(node) + "\n\n"

        if name in BLOCK_TAGS:
            return self._blocks(node)

        # Anything else that reaches block level (e.g. a stray span) becomes a line.
        text = self._inline(node).strip()
        return text + "\n\n" if text else ""

    # Inline

    def _inline_children(self, node: Tag) -> str:
        return "".join(self._inline(child) for child in node.children)

    def _text_without_images(self, node: Tag) -> str:
        """Anchor text, ignoring icons (``<a><img alt="Sword">Sword</a>``)."""
        parts: list[str] = []
        for child in node.children:
            if isinstance(child, Tag):
                if child.name == "img":
                    continue
                if child.find("img") is not None and not child.get_text(strip=True):
                    continue
            parts.append(self._inline(child))
        return "".join(parts).strip()

    def _inline(self, node: PageElement) -> str:
        if isinstance(node, NavigableString):
            return self._text(node)
        if not isinstance(node, Tag):
            return ""
        name = node.name
        classes = _classes(node)
        if name in SKIP_TAGS:
            return ""
        if "rf-wikiitemlink__tip" in classes:  # hover tooltip duplicates the stats
            return ""
        if name == "br":
            return "  \n"

        if name in ("strong", "b"):
            inner = self._inline_children(node).strip()
            return f"**{inner}**" if inner else ""
        if name in ("em", "i"):
            inner = self._inline_children(node).strip()
            return f"*{inner}*" if inner else ""
        if name == "code":
            return "`" + node.get_text().replace("`", "\\`") + "`"
        if name in ("del", "s"):
            inner = self._inline_children(node).strip()
            return f"~~{inner}~~" if inner else ""
        if name == "sup":
            inner = self._inline_children(node).strip()
            return f"^{inner}" if inner else ""
        if name == "sub":
            inner = self._inline_children(node).strip()
            return f"~{inner}" if inner else ""

        if name == "a":
            text = self._text_without_images(node)
            if not text:  # image-only link, nothing textual to keep
                return ""
            raw_href = node.get("href")
            href = (raw_href if isinstance(raw_href, str) else "").strip()
            target = self.resolve_link(href) if href else None
            if target:
                return f"[{_link_text(text)}]({target})"
            return text

        if name == "img":
            # Text-only dump: captions are kept by their wrapper spans; alt text
            # mostly repeats an item name or caption and would add noise.
            return ""

        if name == "span":
            # An inline thumbnail: the caption is the useful part, not the icon.
            if classes & {"rf-wiki__thumb", "rf-wiki__shot", "rf-wiki__figure"}:
                caption = node.select_one(".rf-wiki__caption")
                if caption is not None:
                    text = self._inline_children(caption).strip()
                    return f"*{text}*" if text else ""
            if "rf-wikiblock__quiet" in classes:
                # The wiki already writes the parentheses, e.g. "(Crafting 14)".
                return self._inline_children(node).strip()
            if "rf-wiki__caption" in classes:
                text = self._inline_children(node).strip()
                return f"*{text}*" if text else ""
            if "rf-wikiblock__tag" in classes:
                return self._inline_children(node).strip()
            return self._inline_children(node)

        return self._inline_children(node)

    def _text(self, node: NavigableString) -> str:
        return _escape_text(re.sub(r"\s+", " ", str(node)))

    # Lists

    def _list(self, node: Tag, depth: int = 0) -> str:
        ordered = node.name == "ol"
        lines: list[str] = []
        items = node.find_all("li", recursive=False)
        for index, item in enumerate(items, start=1):
            text_parts: list[str] = []
            nested: list[Tag] = []
            for child in item.children:
                if isinstance(child, Tag) and child.name in ("ul", "ol"):
                    nested.append(child)
                elif isinstance(child, Tag) and child.name in BLOCK_TAGS:
                    part = self._block(child).strip()
                    if part:
                        text_parts.append(part)
                else:
                    text_parts.append(self._inline(child))
            text = " ".join(part.strip() for part in text_parts if part.strip())
            text = re.sub(r"\s+", " ", text).strip()
            marker = f"{index}." if ordered else "-"
            lines.append("    " * depth + f"{marker} {text}".rstrip())
            for sub in nested:
                lines.append(self._list(sub, depth + 1))
        return "\n".join(lines)

    # Tables

    def _table(self, node: Tag) -> str:
        caption_el = node.find("caption")
        caption = self._inline_children(caption_el).strip() if isinstance(caption_el, Tag) else ""

        rows: list[list[str]] = []
        header: list[str] = []

        thead = node.find("thead")
        if isinstance(thead, Tag):
            head_row = thead.find("tr")
            if isinstance(head_row, Tag):
                header = self._row_cells(head_row)

        tbody = node.find("tbody")
        container = tbody if isinstance(tbody, Tag) else node
        for tr in container.find_all("tr", recursive=False):
            if thead is not None and tr.find_parent("thead") is not None:
                continue
            rows.append(self._row_cells(tr))

        if not header:
            if rows:
                header = rows.pop(0)
            else:
                return ""

        width = max([len(header), *(len(r) for r in rows)], default=len(header))
        header = header + [""] * (width - len(header))
        rows = [r + [""] * (width - len(r)) for r in rows]

        # Drop a leading icon-only column (the wiki uses an empty header + images).
        if width > 1 and not header[0] and all(not r[0] for r in rows):
            header = header[1:]
            rows = [r[1:] for r in rows]
            width -= 1

        # Drop "Picture"/"Image" columns: they only ever hold media or a
        # placeholder that repeats the neighbouring name.
        image_headers = {"picture", "image", "icon", "img"}
        keep = [
            index
            for index, value in enumerate(header)
            if value.strip().casefold() not in image_headers
        ]
        if len(keep) < width and len(keep) >= 1:
            header = [header[index] for index in keep]
            rows = [[row[index] for index in keep] for row in rows]
            width = len(keep)

        lines: list[str] = []
        if caption:
            lines.append(f"*{caption}*")
            lines.append("")
        lines.append("| " + " | ".join(header) + " |")
        lines.append("| " + " | ".join("---" for _ in range(width)) + " |")
        for row in rows:
            lines.append("| " + " | ".join(row) + " |")
        return "\n".join(lines)

    def _row_cells(self, row: Tag) -> list[str]:
        cells: list[str] = []
        for cell in row.find_all(["th", "td"], recursive=False):
            text = self._cell(cell)
            raw_span = cell.get("colspan") or 1
            try:
                span = max(1, int(str(raw_span)))
            except (TypeError, ValueError):
                span = 1
            # Repeat the text across the span: a Markdown table has no colspan,
            # and duplicating it keeps each column meaningful.
            cells.extend([text] * span)
        return cells

    def _cell(self, cell: Tag) -> str:
        text = self._inline_children(cell)
        text = re.sub(r"\s+", " ", text).strip()
        return _escape_table_cell(text)

    # Definition lists

    def _dl(self, node: Tag) -> str:
        lines: list[str] = []
        term = ""
        for child in node.children:
            if not isinstance(child, Tag):
                continue
            if child.name == "dt":
                term = self._inline_children(child).strip()
            elif child.name == "dd":
                value = self._inline_children(child).strip()
                if term:
                    lines.append(f"- **{term}:** {value}".rstrip())
                    term = ""
                elif value:
                    lines.append(f"- {value}")
            elif child.name == "div":  # the wiki wraps dt/dd pairs in a div
                dt = child.find("dt")
                dd = child.find("dd")
                if dt is not None or dd is not None:
                    key = self._inline_children(dt).strip() if isinstance(dt, Tag) else ""
                    value = self._inline_children(dd).strip() if isinstance(dd, Tag) else ""
                    line = f"- **{key}:** {value}" if key else f"- {value}"
                    lines.append(line.rstrip())
        return "\n".join(lines)

    # Item cards

    def _item_card(self, node: Tag) -> str:
        """Flatten a ``{{item:...}}`` card into readable Markdown."""
        lines: list[str] = []
        head = node.select_one(".rf-wikiitem__head")
        if head is not None:
            name_el = head.select_one(".rf-wikiitem__name")
            kind_el = head.select_one(".rf-wikiitem__kind")
            name = self._inline_children(name_el).strip() if name_el is not None else ""
            kind = self._inline_children(kind_el).strip() if kind_el is not None else ""
            if name and kind:
                lines.append(f"**{name}** — {kind}")
            elif name:
                lines.append(f"**{name}**")

        facts = node.select_one(".rf-wikiitem__facts")
        if facts is not None:
            facts_md = self._dl(facts).strip()
            if facts_md:
                lines.append(facts_md)

        for desc in node.select(".rf-wikiitem__desc"):
            text = self._inline_children(desc).strip()
            if text:
                lines.append(text)

        more = node.select_one(".rf-wikiitem__more")
        if more is not None:
            text = self._inline_children(more).strip()
            raw_href = more.get("href")
            href = (raw_href if isinstance(raw_href, str) else "").strip()
            target = self.resolve_link(href) if href else None
            if text:
                lines.append(f"[{_link_text(text)}]({target})" if target else text)

        return "\n\n".join(lines)

    # Cleanup

    @staticmethod
    def _clean(text: str) -> str:
        text = re.sub(r"[ \t]+\n", "\n", text)
        # HTML puts newlines between tags, which must not become spaces before
        # punctuation (``**Power** :`` -> ``**Power**:``).
        text = re.sub(r"\s+([,.;:!?%)\]])", r"\1", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip() + "\n"


def _classes(node: Tag) -> set[str]:
    value = node.get("class") or []
    return set(value if isinstance(value, list) else [str(value)])
