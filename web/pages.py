"""The site's page shell: the top bar, the theme, and the page's scripts."""

from __future__ import annotations

import html
from pathlib import Path

STATIC = Path(__file__).parent / "static"


def asset(name: str) -> str:
    """`/static/<name>` with its modification time, so a deploy isn't hidden by
    the hour browsers cache static files for."""
    try:
        version = f"?v={STATIC.joinpath(name).stat().st_mtime_ns // 1_000_000_000:x}"
    except OSError:
        version = ""
    return f"/static/{name}{version}"


def page(title: str, body: str, *, top_left: str, top_right: str = "", scripts: tuple[str, ...] = (),
         styles: tuple[str, ...] = ()) -> str:
    """A whole page.

    Args:
        title: The tab's title (escaped here).
        body: The body's HTML.
        top_left: The top bar's left side (HTML).
        top_right: Its right side (HTML).
        scripts: Files in `/static/` to load, deferred, in order.
        styles: Extra stylesheets in `/static/`, after `site.css`.
    """
    t = html.escape(title)
    js = "".join(f'\n    <script src="{asset(name)}" defer></script>' for name in scripts)
    css = "".join(f'\n    <link rel="stylesheet" href="{asset(name)}">' for name in styles)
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
    <link rel="stylesheet" href="{asset("theme.css")}">
    <link rel="stylesheet" href="{asset("site.css")}">{css}{js}
</head>

<body>
    <div class="top-bar-hover">
        <div class="top-bar single-line">
            <div class="left item-title-wrap">{top_left}</div>
            <div class="right">{top_right}</div>
        </div>
    </div>
{body}
</body>

</html>
"""
