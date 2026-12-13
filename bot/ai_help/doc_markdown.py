"""The Markdown parser of `!ask` site documents, shared by the bot and the site.

The site (`web/doc_render.py`) renders documents with this parser plus its own
render rules, and the bot reads the same parse to tell a model which sections a
draft has, so both always agree on where a heading is and what it's called.

Two core rules run on every parse:

- Section anchors: each heading gets a short `id` (`heading_anchors`), four
  characters made from a hash of its text, so `/d/<doc_id>#k3fa` keeps pointing
  at the same heading when other sections are added, moved or edited. Renaming
  the heading changes its anchor.
- Block hashes: each top-level block, list item, table row, and block directly
  inside a `::: details` section gets `data-h`, a hash of its source lines.
  `static/doc.js` compares them with the hashes a reader saw last time to mark
  what changed, and the site's revision diffs compare two revisions the same way.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_core import StateCore
from markdown_it.token import Token
from mdit_py_plugins.container import container_plugin
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.footnote import footnote_plugin
from mdit_py_plugins.gfm_autolink import gfm_autolink_plugin

ANCHOR_RE = re.compile(r"^[a-z][a-z0-9]{3}$")
# A URL fragment a model may write: `{{document_url#k3fa}}`.
FRAGMENT_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")
BLOCK_HASH_CHARS = 8
WIDGET_LINE_RE = re.compile(r"^::widget\[([^\]\n]*)\]\s*$")
_LETTERS = "abcdefghijklmnopqrstuvwxyz"
_BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"
# Ids the page already uses that a heading anchor could collide with: footnotes are `fn1`, `fn2`, ...
_RESERVED_RE = re.compile(r"^fn\d+$")
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])(?:\s+|$)")
# Block tokens that hash on their own wherever they are.
_ALWAYS_HASHED = frozenset({"list_item_open", "tr_open"})


def valid_link(url: str) -> bool:
    """Whether a link may become a link: only http(s)."""
    return url.lower().startswith(("http://", "https://"))


@dataclass(frozen=True)
class Section:
    """A heading of a document.

    Attributes:
        line: Its 1-based line in the Markdown.
        level: 1 to 6.
        title: Its text, without Markdown.
        anchor: Its id on the page (`ANCHOR_RE`).
    """

    line: int
    level: int
    title: str
    anchor: str


# Anchors


def _anchor_for(key: str) -> str:
    n = int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big")
    out = _LETTERS[n % 26]
    n //= 26
    for _ in range(3):
        out += _BASE36[n % 36]
        n //= 36
    return out


def _anchor_key(title: str) -> str:
    return " ".join(title.lower().split())


def heading_anchors(titles: Iterable[str]) -> list[str]:
    """The anchors of a document's headings, in order.

    A heading's anchor comes from its text alone, so it doesn't change when
    other headings change. A repeated heading, or a rare collision, takes the
    next free anchor of `<text>#2`, `<text>#3`, ...

    Args:
        titles: The headings' text, in document order.

    Returns:
        One distinct anchor per heading.
    """
    taken: set[str] = set()
    out: list[str] = []
    for title in titles:
        key = _anchor_key(title)
        n = 1
        while True:
            anchor = _anchor_for(key if n == 1 else f"{key}#{n}")
            if anchor not in taken and not _RESERVED_RE.match(anchor):
                break
            n += 1
        taken.add(anchor)
        out.append(anchor)
    return out


def inline_text(token: Token) -> str:
    """The plain text of an inline token: its text, code and math, without Markdown."""
    parts: list[str] = []

    def walk(children: list[Token] | None) -> None:
        for child in children or ():
            if child.type in ("text", "code_inline", "math_inline", "math_inline_double"):
                parts.append(child.content)
            elif child.type in ("softbreak", "hardbreak"):
                parts.append(" ")
            elif child.children:
                walk(child.children)

    walk(token.children)
    return " ".join("".join(parts).split())


def _anchor_rule(state: StateCore) -> None:
    tokens = state.tokens
    headings = [i for i, t in enumerate(tokens) if t.type == "heading_open"]
    titles = [inline_text(tokens[i + 1]) if i + 1 < len(tokens) else "" for i in headings]
    for i, anchor in zip(headings, heading_anchors(titles)):
        tokens[i].attrSet("id", anchor)


# Block hashes


def block_hash(text: str) -> str:
    """A short hash of some source text, as `data-h` holds it."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:BLOCK_HASH_CHARS]


def _block_source(lines: list[str], token: Token) -> str:
    start, end = token.map or (0, 0)
    chunk = [line.rstrip() for line in lines[start:end]]
    if token.type == "list_item_open" and chunk:
        # An item's number or bullet isn't its content: renumbering a list changes nothing.
        chunk[0] = _LIST_MARKER_RE.sub("", chunk[0], count=1)
    return token.type + "\n" + "\n".join(chunk).strip("\n")


def _hash_rule(state: StateCore) -> None:
    lines = state.src.split("\n")
    parents: list[Token] = []
    for token in state.tokens:
        if token.nesting == -1:
            if parents:
                parents.pop()
            continue
        if token.block and token.map is not None and token.type != "inline":
            parent = parents[-1] if parents else None
            if (token.level == 0 or token.type in _ALWAYS_HASHED
                    or (parent is not None and parent.type == "container_details_open")):
                token.attrSet("data-h", block_hash(_block_source(lines, token)))
        if token.nesting == 1:
            parents.append(token)


# The parser


def _widget_rule(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """`::widget[id]` on a line of its own."""
    if state.sCount[start] - state.blkIndent >= 4:
        return False
    pos = state.bMarks[start] + state.tShift[start]
    line = state.src[pos:state.eMarks[start]]
    if not line.startswith("::widget["):
        return False
    m = WIDGET_LINE_RE.match(line)
    if m is None:
        return False
    if silent:
        return True
    token = state.push("widget", "", 0)
    token.meta = {"id": m.group(1).strip()}
    token.map = [start, start + 1]
    state.line = start + 1
    return True


def make_parser(*, details_render: Any = None) -> MarkdownIt:
    """A parser for site documents, with anchors and block hashes but the default render rules.

    Args:
        details_render: The render function of `::: details` sections, or None
            for the container plugin's own.

    Returns:
        The parser. The site adds its own render rules to it.
    """
    md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False})
    md.enable(["table", "strikethrough"])
    md.options["tasklists"] = True
    md.options["alerts"] = True
    md.validateLink = valid_link  # type: ignore[method-assign]
    md.use(gfm_autolink_plugin)
    md.use(footnote_plugin, inline=False)
    md.use(dollarmath_plugin, allow_labels=False, allow_space=False, allow_digits=False,
           allow_blank_lines=False, double_inline=True)
    details_args: dict[str, Any] = {"validate": lambda params, *_: params.strip().startswith("details")}
    if details_render is not None:
        details_args["render"] = details_render
    md.use(container_plugin, "details", **details_args)
    md.block.ruler.before("paragraph", "widget", _widget_rule, {"alt": ["paragraph"]})
    md.core.ruler.push("rf_anchors", _anchor_rule)
    md.core.ruler.push("rf_block_hashes", _hash_rule)
    return md


_PARSER = make_parser()


def document_sections(markdown: str) -> list[Section]:
    """A document's headings, with the anchors the site gives them.

    Args:
        markdown: The document's Markdown.

    Returns:
        Its headings in order.
    """
    tokens = _PARSER.parse(markdown or "", {})
    out: list[Section] = []
    for i, token in enumerate(tokens):
        if token.type != "heading_open":
            continue
        anchor = str(token.attrGet("id") or "")
        title = inline_text(tokens[i + 1]) if i + 1 < len(tokens) else ""
        line = token.map[0] + 1 if token.map else 0
        out.append(Section(line=line, level=int(token.tag[1:]) if token.tag[1:].isdigit() else 1,
                           title=title, anchor=anchor))
    return out


def section_anchors(markdown: str) -> frozenset[str]:
    """The anchors of a document's headings."""
    return frozenset(s.anchor for s in document_sections(markdown))
