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
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.token import Token
from markdown_it.utils import OptionsDict
from mdit_py_plugins.container import container_plugin
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.footnote import footnote_plugin
from mdit_py_plugins.gfm_autolink import gfm_autolink_plugin
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

from bot.ai_help.doc_store import ChartSpecError, PublishedDocument, PublishedWidget, parse_chart_spec

# Bump when the HTML output changes, so cached pages and ETags change too.
RENDER_VERSION = 1
MAX_HIGHLIGHT_CHARS = 100_000
_WIDGET_LINE_RE = re.compile(r"^::widget\[([^\]\n]*)\]\s*$")
_LINK_ATTRS = 'rel="nofollow noopener noreferrer" target="_blank"'
_FORMATTER = HtmlFormatter(nowrap=True)

FLAG_MATH = "math"
FLAG_MERMAID = "mermaid"
FLAG_CHART = "chart"
FLAG_WIDGETS = "widgets"
FLAG_CODE = "code"


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _valid_link(url: str) -> bool:
    return url.lower().startswith(("http://", "https://"))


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
# widget), `used` (ids placed so far), `doc_id` and `revision`.


def _code_block(source: str, lang: str, env: dict[str, Any]) -> str:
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
    return f'<div class="code-wrap"{lang_attr}><pre class="hl"><code>{body}</code></pre></div>\n'


def _chart(source: str, env: dict[str, Any]) -> str:
    try:
        spec = parse_chart_spec(source)
    except ChartSpecError as e:
        return (f'<p class="render-error">Chart failed to render: {_esc(str(e))}</p>\n'
                + _code_block(source, "json", env))
    env["flags"].add(FLAG_CHART)
    # JSON inside a script element: escape everything that could end or confuse it.
    data = (json.dumps(spec, ensure_ascii=False, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))
    label = _esc(spec["title"] or "Data chart")
    return (
        f'<div class="chart-wrap" style="height: {spec["height"]}px">'
        f'<canvas role="img" aria-label="{label}"></canvas>'
        f'<script type="application/json" class="chart-spec">{data}</script></div>\n'
    )


def _fence(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    token = tokens[idx]
    info = token.info.strip()
    lang = info.split(maxsplit=1)[0].lower() if info else ""
    source = token.content
    if lang == "mermaid":
        env["flags"].add(FLAG_MERMAID)
        return f'<div class="mermaid-wrap"><pre class="mermaid">{_esc(source)}</pre></div>\n'
    if lang == "math":
        env["flags"].add(FLAG_MATH)
        return f'<div class="math-block">{_esc(source.strip())}</div>\n'
    if lang == "chart":
        return _chart(source, env)
    return _code_block(source, lang, env)


def _indented_code(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    return _code_block(tokens[idx].content, "", env)


def _math_inline(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    env["flags"].add(FLAG_MATH)
    return f'<span class="math-inline">{_esc(tokens[idx].content)}</span>'


def _math_display_inline(self: Any, tokens: list[Token], idx: int, options: OptionsDict,
                         env: dict[str, Any]) -> str:
    env["flags"].add(FLAG_MATH)
    return f'<span class="math-display">{_esc(tokens[idx].content)}</span>'


def _math_block(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    env["flags"].add(FLAG_MATH)
    return f'<div class="math-block">{_esc(tokens[idx].content.strip())}</div>\n'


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
    return '<div class="table-wrap"><table>\n'


def _table_close(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    return "</table></div>\n"


def _details(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    token = tokens[idx]
    if token.nesting == 1:
        summary = token.info.strip()[len("details"):].strip() or "Show details"
        return f'<details class="doc-details"><summary>{_esc(summary)}</summary>\n'
    return "</details>\n"


def _widget_frame(widget: PublishedWidget, env: dict[str, Any]) -> str:
    env["flags"].add(FLAG_WIDGETS)
    caption = f'<figcaption class="widget-title">{_esc(widget.title)}</figcaption>' if widget.title else ""
    label = _esc(widget.title or "Embedded widget")
    src = f"/d/{env['doc_id']}/w/{widget.id}?v={env['revision']}"
    return (
        f'<figure class="widget" data-widget="{_esc(widget.id)}">{caption}'
        f'<iframe class="widget-frame" sandbox="allow-scripts" src="{_esc(src)}" loading="lazy" '
        f'referrerpolicy="no-referrer" title="{label}" style="height: {widget.height}px"></iframe>'
        "</figure>\n"
    )


def _widget(self: Any, tokens: list[Token], idx: int, options: OptionsDict, env: dict[str, Any]) -> str:
    wid = str(tokens[idx].meta.get("id") or "")
    widget = env["widgets"].get(wid)
    if widget is None:
        return f'<p class="render-error">Missing widget: {_esc(wid)}</p>\n'
    if wid in env["used"]:
        return ""
    env["used"].append(wid)
    return _widget_frame(widget, env)


def _widget_rule(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """`::widget[id]` on a line of its own."""
    if state.sCount[start] - state.blkIndent >= 4:
        return False
    pos = state.bMarks[start] + state.tShift[start]
    line = state.src[pos:state.eMarks[start]]
    if not line.startswith("::widget["):
        return False
    m = _WIDGET_LINE_RE.match(line)
    if m is None:
        return False
    if silent:
        return True
    token = state.push("widget", "", 0)
    token.meta = {"id": m.group(1).strip()}
    token.map = [start, start + 1]
    state.line = start + 1
    return True


def _make_parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False})
    md.enable(["table", "strikethrough"])
    md.options["tasklists"] = True
    md.options["alerts"] = True
    md.validateLink = _valid_link  # type: ignore[method-assign]
    md.use(gfm_autolink_plugin)
    md.use(footnote_plugin, inline=False)
    md.use(dollarmath_plugin, allow_labels=False, allow_space=False, allow_digits=False,
           allow_blank_lines=False, double_inline=True)
    md.use(container_plugin, "details", validate=lambda params, *_: params.strip().startswith("details"),
           render=_details)
    md.block.ruler.before("paragraph", "widget", _widget_rule, {"alt": ["paragraph"]})
    md.add_render_rule("fence", _fence)
    md.add_render_rule("code_block", _indented_code)
    md.add_render_rule("math_inline", _math_inline)
    md.add_render_rule("math_inline_double", _math_display_inline)
    md.add_render_rule("math_block", _math_block)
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


def render_document(doc: PublishedDocument) -> RenderedDocument:
    """Render a document's Markdown and widgets.

    Widgets no `::widget[id]` line places are added at the end, in order.

    Args:
        doc: The document.

    Returns:
        The HTML and the features it uses.
    """
    env: dict[str, Any] = {
        "flags": set(),
        "widgets": {w.id: w for w in doc.widgets},
        "used": [],
        "doc_id": doc.id,
        "revision": doc.revision,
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


def doc_page(doc: PublishedDocument, rendered: RenderedDocument) -> str:
    """The whole `/d/<doc_id>` page.

    Only the scripts and styles the document uses are linked.

    Args:
        doc: The document.
        rendered: Its rendered body.

    Returns:
        The page's HTML.
    """
    title = doc.title or "AI Document"
    t = _esc(title)
    head: list[str] = []
    if rendered.has_math:
        head.append('<link rel="stylesheet" href="/static/vendor/katex/katex.min.css">')
        head.append('<script src="/static/vendor/katex/katex.min.js" defer></script>')
    if rendered.has_mermaid:
        head.append('<script src="/static/vendor/mermaid.min.js" defer></script>')
    if rendered.has_chart:
        head.append('<script src="/static/vendor/chart.umd.min.js" defer></script>')
    head.append('<script src="/static/doc.js" defer></script>')
    extra = "\n    ".join(head)
    updated = _timestamp(doc.updated_at)
    stamp = f" · Last updated {updated} UTC" if updated else ""
    return f"""<!DOCTYPE html>
<html lang="en">

<head>
    <meta charset="UTF-8">
    <meta name="robots" content="noindex,noarchive,nofollow">
    <meta name="referrer" content="no-referrer">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="color-scheme" content="dark light">
    <title>{t}</title>
    <link rel="icon" href="/favicon.ico">
    <link rel="stylesheet" href="/static/theme.css">
    <link rel="stylesheet" href="/static/site.css">
    <link rel="stylesheet" href="/static/doc.css">
    {extra}
</head>

<body>
    <div class="top-bar-hover">
        <div class="top-bar single-line">
            <div class="left item-title-wrap"><span class="item-title" title="{t}">{t}</span></div>
            <div class="right">
                <a href="/d/{doc.id}/raw" class="button">[raw]</a>
                <button type="button" class="button" id="copy-link" hidden>[copy url]</button>
            </div>
        </div>
    </div>
    <main class="markdown-content doc" id="doc">
{rendered.body}
        <p class="muted page-note">Generated by !ask AI — double-check important numbers{stamp}.</p>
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
