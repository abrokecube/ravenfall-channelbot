"""The `!aimemories` pages: `/m/<id>`, a channel's (or the global) bot memories.

The bot rewrites the page's file whenever a memory changes
(`bot/ai_help/memory_pages.py`); this renders it on each request, leaving out
memories that have expired since. Nothing here updates by itself: a reload shows
the current memories.
"""

from __future__ import annotations

import html
from datetime import UTC, datetime

from bot.ai_help.memory_pages import MemoryPage, PageEntry
from web.convo_render import time_html
from web.pages import page as _page

KIND_LABELS = (
    ("always", "Always-on", "Followed in every answer."),
    ("recall", "Recall", "Looked up when a question needs them."),
)


def _ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _when(iso: str | None) -> str:
    ts = _ts(iso)
    return time_html(ts, fmt="day") if ts is not None else ""


def entry_row(e: PageEntry) -> str:
    by = html.escape(e.updated_by or e.created_by or "")
    updated = _when(e.updated_at or e.created_at)
    expires = _when(e.expires_at) if e.expires_at else '<span class="muted">never</span>'
    return (
        f'<tr id="m{e.id}" class="mem">'
        f'<td class="mem-id"><a href="#m{e.id}">#{e.id}</a></td>'
        f'<td class="mem-main"><div class="mem-topic">{html.escape(e.topic)}</div>'
        f'<div class="mem-content">{html.escape(e.content)}</div></td>'
        f'<td class="mem-expires"><span class="mem-label">expires </span>{expires}</td>'
        f'<td class="mem-updated"><span class="mem-label">updated </span>{updated}'
        f'{f" <span class=\"muted\">by {by}</span>" if by else ""}</td>'
        "</tr>"
    )


def section(title: str, entries: list[PageEntry], anchor: str) -> str:
    if not entries:
        return ""
    parts = [f'<section class="mem-section" id="{anchor}"><h2>{html.escape(title)} '
             f'<span class="muted">({len(entries)})</span></h2>']
    for kind, label, note in KIND_LABELS:
        group = [e for e in entries if e.kind == kind]
        if not group:
            continue
        rows = "\n".join(entry_row(e) for e in sorted(group, key=lambda e: e.id))
        parts.append(
            f'<h3>{label} <span class="muted">({len(group)}) · {note}</span></h3>\n'
            '<table class="mem-table"><thead><tr><th class="col-id">#</th><th>Memory</th>'
            '<th class="col-expires">Expires</th><th class="col-updated">Updated</th></tr></thead>'
            f"<tbody>\n{rows}\n</tbody></table>"
        )
    parts.append("</section>")
    return "\n".join(parts)


def memories_title(page: MemoryPage) -> str:
    return "Global bot memories" if page.is_global else f"Bot memories · #{page.channel}"


def memories_page(page: MemoryPage, *, now: datetime | None = None) -> str:
    """The `/m/<id>` page, without memories that have expired by `now`."""
    now = now or datetime.now(UTC)
    live = [e for e in page.entries if not e.expired(now)]
    title = memories_title(page)
    if page.is_global:
        sections = section("Every channel", live, "global")
    else:
        sections = (section(f"#{page.channel}", [e for e in live if not e.is_global], "channel")
                    + section("Every channel", [e for e in live if e.is_global], "global"))
    count = len(live)
    lead = (f"{count} memor{'y' if count == 1 else 'ies'} the bot keeps in mind when answering "
            f"<code>!ask</code>{'' if page.is_global else f' in #{html.escape(page.channel)}'}. "
            "Trusted members change them through <code>!ask</code>; <code>!aiforget &lt;id&gt;</code> deletes one.")
    updated = _when(page.updated_at)
    body = f"""    <main class="markdown-content memories">
        <h1>{html.escape(title)}</h1>
        <p class="muted">{lead}</p>
        {sections or '<p>No memories right now.</p>'}
        <p class="muted page-note">Last changed {updated}. Reload the page for the latest. <span id="time-note">Times are UTC.</span></p>
    </main>"""
    t = html.escape(title)
    return _page(title, body, top_left=f'<span class="item-title" title="{t}">{t}</span>',
                 top_right='<span class="info">[reload for the latest]</span>', scripts=("conv.js",))


def memories_not_found_page() -> str:
    body = """    <main class="simple-page">
        <h1>¯\\_(ツ)_/¯</h1>
        <p>These memories aren't available. The link may be wrong; run <code>!aimemories</code> for the current one.</p>
    </main>"""
    return _page("Not found", body, top_left="<span>404</span>", top_right='<a href="/" class="button">[home]</a>')
