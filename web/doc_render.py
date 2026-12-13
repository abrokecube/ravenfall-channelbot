"""Published `!ask` documents (`/d/<doc_id>`) and their widgets, as HTML.

`render_document` turns a document's Markdown into HTML with markdown-it-py:
GitHub-flavored Markdown (tables, strikethrough, task lists, footnotes, alerts
and autolinks), `::: details Summary` sections, Pygments highlighting, KaTeX
math, Mermaid diagrams, `chart` fences and `::widget[id]` frames. Raw HTML is
escaped, and only http(s) links become links. Math, diagrams and charts are
left as escaped source or JSON for `static/doc.js` to draw, so the page only
loads the scripts a document uses (`RenderedDocument.flags`).

Each widget runs in its own `sandbox="allow-scripts"` frame (no
`allow-same-origin`, so its origin is opaque), served by `render_widget`.

The parser itself is `bot/ai_help/doc_markdown.py`'s, shared with the bot:
headings get their section anchors (with a `#` link here), and blocks their
`data-h` hashes. `doc_page` shows the latest revision, an earlier one or the
changes between two (`DocView`); `history_page` and `diff_source_page` are a
document's revision list and line diff.
"""

from __future__ import annotations

import difflib
import html
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.token import Token
from markdown_it.utils import OptionsDict
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

from bot.ai_help.doc_markdown import block_hash, make_parser
from bot.ai_help.doc_store import ChartSpecError, PublishedDocument, PublishedWidget, parse_chart_spec

# Bump when the HTML output changes, so cached pages and ETags change too.
RENDER_VERSION = 2
MAX_HIGHLIGHT_CHARS = 100_000
_DATA_H_RE = re.compile(r'data-h="([0-9a-f]+)"')
_LINK_ATTRS = 'rel="nofollow noopener noreferrer" target="_blank"'
_FORMATTER = HtmlFormatter(nowrap=True)

FLAG_MATH = "math"
FLAG_MERMAID = "mermaid"
FLAG_CHART = "chart"
FLAG_WIDGETS = "widgets"
FLAG_CODE = "code"


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _h(token: Token) -> str:
    """The token's ` data-h="..."` attribute, or nothing."""
    value = token.attrGet("data-h")
    return f' data-h="{_esc(str(value))}"' if value else ""


@dataclass(frozen=True)
class RenderedDocument:
    """A document's body HTML and the features it uses.

    Attributes:
        body: The document's HTML, widgets included.
        flags: The features used: `math`, `mermaid`, `chart`, `widgets`, `code`.
    """

    body: str
    flags: frozenset[str]

    @property
    def hashes(self) -> frozenset[str]:
        """The `data-h` hashes of its blocks."""
        return frozenset(_DATA_H_RE.findall(self.body))

    @property
    def has_math(self) -> bool:
        return FLAG_MATH in self.flags

    @property
    def has_mermaid(self) -> bool:
        return FLAG_MERMAID in self.flags

    @property
    def has_chart(self) -> bool:
        return FLAG_CHART in self.flags

    @property
    def has_widgets(self) -> bool:
        return FLAG_WIDGETS in self.flags

    @property
    def has_code(self) -> bool:
        return FLAG_CODE in self.flags


# Render rules. Each gets the render `env`: `flags` (a set), `widgets` (id ->
# widget), `used` (ids placed so far), `doc_id`, `revision` and `widget_base`
# (the path widget frames load from). Blocks keep the `data-h` hash the shared
# parser gave them (`bot/ai_help/doc_markdown.py`).


def _code_block(source: str, lang: str, env: dict[str, Any], h: str = "") -> str:
    env["flags"].add(FLAG_CODE)
    body = ""
    if lang and len(source) <= MAX_HIGHLIGHT_CHARS:
        try:
            body = highlight(source, get_lexer_by_name(lang), _FORMATTER)
        except ClassNotFound:
            body = ""
    if not body:
        body = _esc(source)
    lang_attr = f' data-lang="{_esc(lang)}"' if lang else ""
    return f'<div class="code-wrap"{lang_attr}{h}><pre class="hl"><code>{body}</code></pre></div>\n'


def _chart(source: str, env: dict[str, Any], h: str = "") -> str:
    try:
        spec = parse_chart_spec(source)
    except ChartSpecError as e:
        return (f'<p class="render-error"{h}>Chart failed to render: {_esc(str(e))}</p>\n'
                + _code_block(source, "json", env))
    env["flags"].add(FLAG_CHART)
    # JSON inside a script element: escape everything that could end or confuse it.
    data = (json.dumps(spec, ensure_ascii=False, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))
    label = _esc(spec["title"] or "Data chart")
    return (
        f'<div class="chart-wrap"{h} style="height: {spec["height"]}px">'
        f'<canvas role="img" aria-label="{label}"></canvas>'
        f'<script type="application/json" class="chart-spec">{data}</script></div>\n'
    )


def _fence(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    token = tokens[idx]
    info = token.info.strip()
    lang = info.split(maxsplit=1)[0].lower() if info else ""
    source = token.content
    h = _h(token)
    if lang == "mermaid":
        env["flags"].add(FLAG_MERMAID)
        return f'<div class="mermaid-wrap"{h}><pre class="mermaid">{_esc(source)}</pre></div>\n'
    if lang == "math":
        env["flags"].add(FLAG_MATH)
        return f'<div class="math-block"{h}>{_esc(source.strip())}</div>\n'
    if lang == "chart":
        return _chart(source, env, h)
    return _code_block(source, lang, env, h)


def _indented_code(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    return _code_block(tokens[idx].content, "", env, _h(tokens[idx]))


def _math_inline(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    env["flags"].add(FLAG_MATH)
    return f'<span class="math-inline">{_esc(tokens[idx].content)}</span>'


def _math_display_inline(self: Any, tokens: list[Token], idx: int, options: OptionsDict,
                         env: dict[str, Any]) -> str:
    env["flags"].add(FLAG_MATH)
    return f'<span class="math-display">{_esc(tokens[idx].content)}</span>'


def _math_block(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    env["flags"].add(FLAG_MATH)
    return f'<div class="math-block"{_h(tokens[idx])}>{_esc(tokens[idx].content.strip())}</div>\n'


def _heading_close(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    # The `#` link to the heading's section, from its anchor (the open token's `id`).
    anchor = ""
    for i in range(idx - 1, -1, -1):
        if tokens[i].type == "heading_open":
            anchor = str(tokens[i].attrGet("id") or "")
            break
    link = (f' <a class="heading-link" href="#{_esc(anchor)}" aria-label="Link to this section">#</a>'
            if anchor else "")
    return f"{link}</{tokens[idx].tag}>\n"


def _link_open(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    href = str(tokens[idx].attrGet("href") or "")
    return f'<a href="{_esc(href)}" {_LINK_ATTRS}>'


def _image(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    # Images from other sites are blocked by the page's CSP, so link them instead.
    token = tokens[idx]
    src = str(token.attrGet("src") or "")
    alt = self.renderInlineAsText(token.children or [], options, env) or "External image"
    return f'<a class="image-link" href="{_esc(src)}" {_LINK_ATTRS}>{_esc(alt)}</a>'


def _table_open(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    return f'<div class="table-wrap"{_h(tokens[idx])}><table>\n'


def _table_close(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    return "</table></div>\n"


def _details(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    token = tokens[idx]
    if token.nesting == 1:
        summary = token.info.strip()[len("details"):].strip() or "Show details"
        return f'<details class="doc-details"{_h(token)}><summary>{_esc(summary)}</summary>\n'
    return "</details>\n"


def _widget_hash(widget: PublishedWidget, line_hash: str) -> str:
    # The widget's content counts too: editing it changes the block even when its line doesn't.
    content = json.dumps(widget.to_json(), ensure_ascii=False, sort_keys=True)
    return block_hash(f"widget\n{line_hash}\n{content}")


def _widget_frame(widget: PublishedWidget, env: dict[str, Any], line_hash: str = "") -> str:
    env["flags"].add(FLAG_WIDGETS)
    caption = f'<figcaption class="widget-title">{_esc(widget.title)}</figcaption>' if widget.title else ""
    label = _esc(widget.title or "Embedded widget")
    src = f"{env['widget_base']}{widget.id}?v={env['revision']}"
    return (
        f'<figure class="widget" data-widget="{_esc(widget.id)}" data-h="{_widget_hash(widget, line_hash)}">'
        f'{caption}<iframe class="widget-frame" sandbox="allow-scripts" src="{_esc(src)}" loading="lazy" '
        f'referrerpolicy="no-referrer" title="{label}" style="height: {widget.height}px"></iframe>'
        "</figure>\n"
    )


def _widget(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    token = tokens[idx]
    wid = str(token.meta.get("id") or "")
    widget = env["widgets"].get(wid)
    if widget is None:
        return f'<p class="render-error"{_h(token)}>Missing widget: {_esc(wid)}</p>\n'
    if wid in env["used"]:
        return ""
    env["used"].append(wid)
    return _widget_frame(widget, env, str(token.attrGet("data-h") or ""))


def _make_parser() -> MarkdownIt:
    md = make_parser(details_render=_details)
    md.add_render_rule("fence", _fence)
    md.add_render_rule("code_block", _indented_code)
    md.add_render_rule("math_inline", _math_inline)
    md.add_render_rule("math_inline_double", _math_display_inline)
    md.add_render_rule("math_block", _math_block)
    md.add_render_rule("heading_close", _heading_close)
    md.add_render_rule("link_open", _link_open)
    md.add_render_rule("image", _image)
    md.add_render_rule("table_open", _table_open)
    md.add_render_rule("table_close", _table_close)
    md.add_render_rule("widget", _widget)
    return md


_PARSER = _make_parser()


def render_markdown(markdown: str) -> RenderedDocument:
    """Render Markdown with no widgets (for tests and previews).

    Args:
        markdown: The Markdown.

    Returns:
        The HTML and the features it uses.
    """
    return render_document(PublishedDocument(id="0" * 16, title="", markdown=markdown))


def render_document(doc: PublishedDocument, *, widget_base: str | None = None) -> RenderedDocument:
    """Render a document's Markdown and widgets.

    Widgets no `::widget[id]` line places are added at the end, in order.

    Args:
        doc: The document.
        widget_base: The path its widget frames load from, ending in `/`:
            `/d/<doc_id>/w/` (the default) for the latest revision, or
            `/d/<doc_id>/v/<n>/w/` for an earlier one.

    Returns:
        The HTML and the features it uses.
    """
    env: dict[str, Any] = {
        "flags": set(),
        "widgets": {w.id: w for w in doc.widgets},
        "used": [],
        "doc_id": doc.id,
        "revision": doc.revision,
        "widget_base": widget_base or f"/d/{doc.id}/w/",
    }
    parts = [_PARSER.render(doc.markdown, env)]
    for widget in doc.widgets:
        if widget.id not in env["used"]:
            env["used"].append(widget.id)
            parts.append(_widget_frame(widget, env))
    return RenderedDocument(body="".join(parts), flags=frozenset(env["flags"]))


def _timestamp(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ""


VIEW_LATEST = "latest"
VIEW_REVISION = "revision"
VIEW_DIFF = "diff"


@dataclass(frozen=True)
class DocView:
    """Which page of a document is shown.

    Attributes:
        kind: `latest` (`/d/<doc_id>`), `revision` (`/d/<doc_id>/v/<n>`) or
            `diff` (`/d/<doc_id>/diff/<a>..<b>`, the rendered view).
        latest: The document's latest revision.
        compare_from: For a diff, the earlier revision.
        compare_hashes: For a diff, the earlier revision's block hashes:
            `doc.js` marks every block of this one that isn't among them.
    """

    kind: str = VIEW_LATEST
    latest: int = 0
    compare_from: int = 0
    compare_hashes: frozenset[str] = frozenset()


def _head(title: str, extra: str = "") -> str:
    return f"""<head>
    <meta charset="UTF-8">
    <meta name="robots" content="noindex,noarchive,nofollow">
    <meta name="referrer" content="no-referrer">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="color-scheme" content="dark light">
    <title>{_esc(title)}</title>
    <link rel="icon" href="/favicon.ico">
    <link rel="stylesheet" href="/static/theme.css">
    <link rel="stylesheet" href="/static/site.css">
    <link rel="stylesheet" href="/static/doc.css">
    {extra}
</head>"""


def _top_bar(title: str, right: str) -> str:
    t = _esc(title)
    return f"""    <div class="top-bar-hover">
        <div class="top-bar single-line">
            <div class="left item-title-wrap"><span class="item-title" title="{t}">{t}</span></div>
            <div class="right">
                {right}
            </div>
        </div>
    </div>"""


def _json_script(element_id: str, data: Any) -> str:
    text = (json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))
    return f'<script type="application/json" id="{element_id}">{text}</script>'


def doc_page(doc: PublishedDocument, rendered: RenderedDocument, view: DocView | None = None) -> str:
    """A document page: its latest revision, an earlier one, or the changes between two.

    Only the scripts and styles the document uses are linked.

    Args:
        doc: The document (the revision shown).
        rendered: Its rendered body.
        view: Which page this is; the latest revision when None.

    Returns:
        The page's HTML.
    """
    view = view or DocView(latest=doc.revision)
    latest = max(view.latest, doc.revision)
    title = doc.title or "AI Document"
    head: list[str] = []
    if rendered.has_math:
        head.append('<link rel="stylesheet" href="/static/vendor/katex/katex.min.css">')
        head.append('<script src="/static/vendor/katex/katex.min.js" defer></script>')
    if rendered.has_mermaid:
        head.append('<script src="/static/vendor/mermaid.min.js" defer></script>')
    if rendered.has_chart:
        head.append('<script src="/static/vendor/chart.umd.min.js" defer></script>')
    head.append('<script src="/static/doc.js" defer></script>')
    base = f"/d/{doc.id}"
    rev = doc.revision
    updated = _timestamp(doc.updated_at)

    buttons: list[str] = []
    if latest > 1:
        buttons.append(f'<a href="{base}/history" class="button">[history]</a>')
    raw = f"{base}/raw" if view.kind == VIEW_LATEST else f"{base}/v/{rev}/raw"
    buttons.append(f'<a href="{raw}" class="button">[raw]</a>')
    buttons.append('<button type="button" class="button" id="copy-link" hidden>[copy url]</button>')

    banner = ""
    compare = ""
    if view.kind == VIEW_REVISION:
        when = f", published {updated} UTC" if updated else ""
        links = [f'<a href="{base}">[latest]</a>', f'<a href="{base}/history">[history]</a>']
        if rev > 1:
            links.append(f'<a href="{base}/diff/{rev - 1}..{rev}">[what changed]</a>')
        banner = (f'<p class="doc-banner" id="doc-banner">You\'re viewing revision {rev} of {latest}{when}. '
                  f'{" ".join(links)}</p>')
    elif view.kind == VIEW_DIFF:
        a = view.compare_from
        newest = f'<a href="{base}">[latest]</a>' if rev == latest else f'<a href="{base}/v/{rev}">[revision {rev}]</a>'
        banner = (f'<p class="doc-banner" id="doc-banner">Changes from revision {a} to {rev}: highlighted blocks '
                  f'are new or edited. <a href="{base}/diff/{a}..{rev}?view=source">[source diff]</a> '
                  f'{newest} <a href="{base}/history">[history]</a></p>')
        compare = _json_script("doc-compare", sorted(view.compare_hashes))
    else:
        banner = '<p class="doc-banner" id="doc-banner" hidden></p>'

    if view.kind == VIEW_LATEST:
        stamp = f" · Last updated {updated} UTC" if updated else ""
    else:
        stamp = f" · Revision {rev}, published {updated} UTC" if updated else f" · Revision {rev}"
    page_title = title if view.kind == VIEW_LATEST else f"{title} (revision {rev})"
    extra = "\n    ".join(head)
    return f"""<!DOCTYPE html>
<html lang="en">

{_head(page_title, extra)}

<body>
{_top_bar(title, chr(10).join(buttons))}
    <main class="markdown-content doc" id="doc" data-doc="{doc.id}" data-rev="{rev}" data-latest="{latest}" data-view="{view.kind}">
        {banner}
        {compare}
{rendered.body}
        <p class="muted page-note">Generated by !ask AI — double-check important numbers{stamp}.</p>
    </main>
</body>

</html>
"""


@dataclass(frozen=True)
class RevisionRow:
    """One row of a document's history page.

    Attributes:
        revision: The revision.
        updated_at: When it was published (ISO-8601 UTC).
        added: Lines added since the revision before it.
        removed: Lines removed since the revision before it.
        widgets_changed: Widgets added, removed or edited since the revision before it.
        sections: The headings added or renamed since the revision before it.
    """

    revision: int
    updated_at: str
    added: int = 0
    removed: int = 0
    widgets_changed: int = 0
    sections: tuple[str, ...] = ()


def history_page(doc: PublishedDocument, rows: list[RevisionRow]) -> str:
    """`/d/<doc_id>/history`: every revision of a document, newest first.

    Args:
        doc: The latest revision.
        rows: One row per revision, newest first.

    Returns:
        The page's HTML.
    """
    title = doc.title or "AI Document"
    base = f"/d/{doc.id}"
    items: list[str] = []
    for row in rows:
        rev = row.revision
        when = _timestamp(row.updated_at)
        view = base if rev == doc.revision else f"{base}/v/{rev}"
        label = f"Revision {rev}" + (" (latest)" if rev == doc.revision else "")
        if rev == 1:
            change = "First published"
        else:
            parts = [f'<span class="diff-add">+{row.added}</span> <span class="diff-del">−{row.removed}</span> lines']
            if row.widgets_changed:
                parts.append(f"{row.widgets_changed} widget{'s' if row.widgets_changed != 1 else ''} changed")
            change = " · ".join(parts)
        links = [f'<a href="{view}">[view]</a>']
        if rev > 1:
            links.append(f'<a href="{base}/diff/{rev - 1}..{rev}">[changes]</a>')
            links.append(f'<a href="{base}/diff/{rev - 1}..{rev}?view=source">[source diff]</a>')
        sections = ""
        if row.sections:
            shown = ", ".join(_esc(s) for s in row.sections[:6])
            more = f" and {len(row.sections) - 6} more" if len(row.sections) > 6 else ""
            sections = f'<div class="muted revision-sections">New or renamed sections: {shown}{more}</div>'
        items.append(
            f'<li class="revision"><div class="revision-head"><strong>{label}</strong>'
            f'<span class="muted">{_esc(when)} UTC</span></div>'
            f'<div class="revision-change">{change}</div>{sections}'
            f'<div class="revision-links">{" ".join(links)}</div></li>'
        )
    right = f'<a href="{base}" class="button">[latest]</a>'
    return f"""<!DOCTYPE html>
<html lang="en">

{_head(f"{title} (history)")}

<body>
{_top_bar(title, right)}
    <main class="markdown-content doc" id="doc-history">
        <h1>History</h1>
        <p class="muted">Every revision is kept until the document expires.</p>
        <ol class="revisions">
{chr(10).join(items)}
        </ol>
    </main>
</body>

</html>
"""


def _widget_lines(widgets: tuple[PublishedWidget, ...]) -> list[str]:
    lines: list[str] = []
    for w in widgets:
        lines.append(f"::widget[{w.id}] title={w.title!r} height={w.height} libs={','.join(w.libs) or '-'}")
        lines.extend(w.html.splitlines())
        lines.append("")
    return lines


def diff_lines(old: PublishedDocument, new: PublishedDocument) -> list[str]:
    """A unified diff of two revisions' Markdown and widgets, without its `---`/`+++` header."""
    old_lines = old.markdown.splitlines()
    new_lines = new.markdown.splitlines()
    out = list(difflib.unified_diff(old_lines, new_lines, lineterm="", n=3))[2:]
    if old.widgets != new.widgets:
        changed = list(difflib.unified_diff(_widget_lines(old.widgets), _widget_lines(new.widgets),
                                            lineterm="", n=2))[2:]
        if changed:
            out.append("@@ widgets @@")
            out.extend(changed)
    if old.title != new.title:
        out.extend(["@@ title @@", f"-{old.title}", f"+{new.title}"])
    return out


def diff_source_page(doc: PublishedDocument, old: PublishedDocument, new: PublishedDocument, latest: int) -> str:
    """`/d/<doc_id>/diff/<a>..<b>?view=source`: a line diff of two revisions' Markdown.

    Args:
        doc: The latest revision (for the title).
        old: The earlier revision.
        new: The later revision.
        latest: The latest revision number.

    Returns:
        The page's HTML.
    """
    title = doc.title or "AI Document"
    base = f"/d/{doc.id}"
    lines = diff_lines(old, new)
    rows: list[str] = []
    for line in lines:
        if line.startswith("@@"):
            cls = "diff-hunk"
        elif line.startswith("+"):
            cls = "diff-add"
        elif line.startswith("-"):
            cls = "diff-del"
        else:
            cls = "diff-ctx"
        rows.append(f'<span class="{cls}">{_esc(line) or " "}</span>')
    # Each line is a block of its own, so no newlines between them.
    body = "".join(rows) if rows else '<span class="diff-ctx">No changes.</span>'
    a, b = old.revision, new.revision
    newest = f'<a href="{base}">[latest]</a>' if b == latest else f'<a href="{base}/v/{b}">[revision {b}]</a>'
    return f"""<!DOCTYPE html>
<html lang="en">

{_head(f"{title} (revision {a} to {b})")}

<body>
{_top_bar(title, f'<a href="{base}/history" class="button">[history]</a>')}
    <main class="markdown-content doc" id="doc-diff">
        <p class="doc-banner">Source changes from revision {a} to {b}. <a href="{base}/diff/{a}..{b}">[rendered]</a> {newest}</p>
        <div class="code-wrap"><pre class="diff"><code>{body}</code></pre></div>
    </main>
</body>

</html>
"""


def doc_not_found_page(retention_days: int) -> str:
    """The `/d/...` 404 page.

    Args:
        retention_days: How long documents are kept.

    Returns:
        The page's HTML.
    """
    return f"""<!DOCTYPE html>
<html lang="en">

<head>
    <meta charset="UTF-8">
    <meta name="robots" content="noindex,noarchive,nofollow">
    <meta name="referrer" content="no-referrer">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="color-scheme" content="dark light">
    <title>Document not found</title>
    <link rel="icon" href="/favicon.ico">
    <link rel="stylesheet" href="/static/theme.css">
    <link rel="stylesheet" href="/static/site.css">
</head>

<body>
    <div class="top-bar-hover">
        <div class="top-bar single-line">
            <div class="left item-title-wrap"><span>404</span></div>
            <div class="right"><a href="/" class="button">[home]</a></div>
        </div>
    </div>
    <main class="simple-page">
        <h1>Document not found</h1>
        <p>No document exists at this URL. Saved documents expire {retention_days} days after their
        last edit, or the link may be mistyped.</p>
    </main>
</body>

</html>
"""


# Widgets

WIDGET_THEME_CSS = """:root {
    color-scheme: light dark;
    --bg: light-dark(#fff, #111);
    --text: light-dark(#000, #ddd);
    --muted: light-dark(rgb(0 0 0 / 0.55), rgb(221 221 221 / 0.55));
    --line: light-dark(rgb(0 0 0 / 0.15), rgb(221 221 221 / 0.15));
    --hover: light-dark(rgb(0 0 0 / 0.1), rgb(221 221 221 / 0.15));
    --field-bg: light-dark(rgb(0 0 0 / 0.035), rgb(255 255 255 / 0.04));
    --focus: light-dark(#005fcc, #8bbcff);
    --success: light-dark(#176b36, #83c995);
    --error: light-dark(#a4262c, #e4a0a5);
    --chart-1: light-dark(#2f6fdf, #7aa7ff);
    --chart-2: light-dark(#d9480f, #ff9b6a);
    --chart-3: light-dark(#2b8a3e, #7dd189);
    --chart-4: light-dark(#ae3ec9, #dd9cf0);
    --chart-5: light-dark(#c92a2a, #ff8787);
    --chart-6: light-dark(#0c8599, #66d9e8);
}
html { background: var(--bg); color: var(--text); }
body {
    margin: 0;
    padding: 8px;
    font-family: "Sometype Mono", Consolas, "Courier New", monospace;
    font-size: 0.9em;
    line-height: 1.45;
    background: var(--bg);
    color: var(--text);
    overflow-wrap: break-word;
}
a { color: inherit; }
button, input, select, textarea { font: inherit; color: inherit; }
button {
    padding: 2px 8px;
    border: 1px solid var(--line);
    border-radius: 0;
    background: var(--field-bg);
    cursor: pointer;
}
button:hover { background: var(--hover); }
input, select, textarea {
    padding: 2px 4px;
    border: 1px solid var(--line);
    border-radius: 0;
    background: var(--field-bg);
}
:focus-visible { outline: 1px solid var(--focus); outline-offset: 2px; }
table { border-collapse: collapse; }
th, td { padding: 2px 8px; border: 1px solid var(--line); text-align: left; }
#rf-widget-error {
    margin-top: 8px;
    padding: 6px 8px;
    border: 1px solid var(--error);
    color: var(--error);
    white-space: pre-wrap;
}
"""

# Runs before the widget: reports script errors in the widget and keeps the
# parent frame as tall as the content.
WIDGET_BRIDGE_JS = """(function () {
    var shown = 0;
    function showError(text) {
        if (shown >= 5) return;
        shown += 1;
        var box = document.getElementById("rf-widget-error");
        if (!box) {
            box = document.createElement("div");
            box.id = "rf-widget-error";
            box.setAttribute("role", "alert");
            (document.body || document.documentElement).appendChild(box);
        }
        var line = document.createElement("div");
        line.textContent = "Error in widget: " + text;
        box.appendChild(line);
    }
    window.addEventListener("error", function (e) {
        showError((e.message || "Runtime error") + (e.lineno ? " (line " + e.lineno + ")" : ""));
    });
    window.addEventListener("unhandledrejection", function (e) {
        var r = e.reason;
        showError(r && r.message ? r.message : String(r));
    });
    window.rfColor = function (name) {
        var probe = document.createElement("span");
        probe.style.display = "none";
        probe.style.color = "var(" + name + ")";
        document.documentElement.appendChild(probe);
        var color = getComputedStyle(probe).color;
        probe.remove();
        return color;
    };
    var last = 0;
    function send() {
        var h = Math.ceil(document.documentElement.getBoundingClientRect().height);
        if (Math.abs(h - last) < 2) return;
        last = h;
        parent.postMessage({ type: "rf-widget-resize", height: h }, "*");
    }
    function start() {
        send();
        if (window.ResizeObserver) {
            new ResizeObserver(send).observe(document.documentElement);
        } else {
            setInterval(send, 500);
        }
    }
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", start);
    } else {
        start();
    }
    window.addEventListener("load", send);
})();"""


def render_widget(widget: PublishedWidget, *, static_origin: str) -> str:
    """A widget's page: its HTML in a shell with the site's theme.

    The shell sets the theme's CSS variables, loads the libraries the widget
    asked for from `static_origin` (the frame's origin is opaque, so these must
    be absolute), shows script errors in the widget, and posts its height to the
    parent page.

    Args:
        widget: The widget.
        static_origin: The site's origin, like `https://rf.borkedcube.moe`.

    Returns:
        The widget page's HTML.
    """
    origin = static_origin.rstrip("/")
    libs: list[str] = []
    if "katex" in widget.libs:
        libs.append(f'<link rel="stylesheet" href="{_esc(origin)}/static/vendor/katex/katex.min.css">')
        libs.append(f'<script src="{_esc(origin)}/static/vendor/katex/katex.min.js"></script>')
    if "chart" in widget.libs:
        libs.append(f'<script src="{_esc(origin)}/static/vendor/chart.umd.min.js"></script>')
    lib_tags = "\n".join(libs)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="light dark">
<title>{_esc(widget.title or widget.id)}</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Sometype+Mono:ital,wght@0,400..700;1,400..700&amp;display=swap">
<style>
{WIDGET_THEME_CSS}</style>
<script>
{WIDGET_BRIDGE_JS}
</script>
{lib_tags}
</head>
<body>
{widget.html}
</body>
</html>
"""
