"""The Markdown the `!aisessions` paste uses, as HTML.

`render_conversation` writes a narrow subset: `#`/`##`/`###` headings, `- ` list
items, paragraphs, and inline `` `code` ``, `**bold**`, `<https://…>` autolinks
and backslash escapes (`md_escape`). This renders that subset and nothing else;
everything else is shown as text. All text is HTML-escaped, and only http(s)
autolinks become links.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

_INLINE = re.compile(
    r"\\(?P<esc>[\\`*_\[\]<>~|#+\-.!(){}])"
    r"|`(?P<code>[^`]+)`"
    r"|\*\*(?P<bold>.+?)\*\*"
    r"|<(?P<url>https?://[^\s<>]+)>"
)
_HEADING = re.compile(r"^(#{1,6}) (.*)$")


def inline(text: str) -> str:
    """One line of Markdown as HTML."""
    out: list[str] = []
    pos = 0
    for m in _INLINE.finditer(text):
        out.append(html.escape(text[pos:m.start()], quote=False))
        if m.group("esc") is not None:
            out.append(html.escape(m.group("esc"), quote=False))
        elif m.group("code") is not None:
            out.append(f"<code>{html.escape(m.group('code'), quote=False)}</code>")
        elif m.group("bold") is not None:
            out.append(f"<strong>{inline(m.group('bold'))}</strong>")
        else:
            url = m.group("url")
            out.append(
                f'<a href="{html.escape(url)}" rel="nofollow noopener noreferrer" target="_blank">'
                f"{html.escape(url, quote=False)}</a>"
            )
        pos = m.end()
    out.append(html.escape(text[pos:], quote=False))
    return "".join(out)


@dataclass(frozen=True)
class Block:
    """One block: `h1`…`h6`, `p`, or `li` (consecutive items share a list)."""

    tag: str
    html: str


def blocks(markdown: str) -> list[Block]:
    out: list[Block] = []
    para: list[str] = []

    def end_para() -> None:
        if para:
            out.append(Block("p", inline(" ".join(para))))
            para.clear()

    for raw in markdown.splitlines():
        line = raw.rstrip()
        if not line:
            end_para()
            continue
        m = _HEADING.match(line)
        if m is not None:
            end_para()
            out.append(Block(f"h{len(m.group(1))}", inline(m.group(2))))
        elif line.startswith("- "):
            end_para()
            out.append(Block("li", inline(line[2:])))
        else:
            para.append(line)
    end_para()
    return out


def to_html(markdown: str) -> str:
    """The whole document."""
    parts: list[str] = []
    in_list = False
    for b in blocks(markdown):
        if b.tag == "li":
            if not in_list:
                parts.append("<ul>")
                in_list = True
            parts.append(f"<li>{b.html}</li>")
            continue
        if in_list:
            parts.append("</ul>")
            in_list = False
        parts.append(f"<{b.tag}>{b.html}</{b.tag}>")
    if in_list:
        parts.append("</ul>")
    return "\n".join(parts)
