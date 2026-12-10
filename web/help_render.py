"""The bot's command list (`!help`) as HTML: `/help` and `/help/all`.

The bot saves the list as `help.json` (`bot/helppage.py`). `/help` shows the
commands every viewer can use and `/help/all` adds the mod, admin and owner
ones with a badge. Each command has an anchor (`/help#stock`) that `!help
<command>` links to. A sidebar lists every command by category; `static/help.js`
adds its filter box, marks the section in view, and makes the sidebar a drawer
on narrow screens. Every block is Markdown from the bot, rendered like an
`!ask` document (no raw HTML).
"""

from __future__ import annotations

import html
from datetime import datetime

from bot.helppage import HelpCategory, HelpCommand, HelpPage
from web.doc_render import render_markdown

# Bump when the HTML output changes, so cached pages and ETags change too.
HELP_RENDER_VERSION = 2
# The category whose guide (the syntax primer) starts open.
OPEN_GUIDE = "Help"
_RESTRICTED = ' class="restricted" title="Not everyone can use this"'


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _md(markdown: str) -> str:
    return render_markdown(markdown).body if markdown.strip() else ""


def _head(title: str, *, scripts: bool) -> str:
    js = ('\n    <script src="/static/doc.js" defer></script>'
          '\n    <script src="/static/help.js" defer></script>') if scripts else ""
    return f"""<!DOCTYPE html>
<html lang="en">

<head>
    <meta charset="UTF-8">
    <meta name="referrer" content="no-referrer">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="color-scheme" content="dark light">
    <title>{_esc(title)}</title>
    <link rel="icon" href="/favicon.ico">
    <link rel="stylesheet" href="/static/theme.css">
    <link rel="stylesheet" href="/static/site.css">
    <link rel="stylesheet" href="/static/doc.css">
    <link rel="stylesheet" href="/static/help.css">{js}
</head>
"""


def _search_text(cmd: HelpCommand) -> str:
    return " ".join([cmd.display, cmd.name, *cmd.aliases, cmd.summary]).lower()


def _command(cmd: HelpCommand) -> str:
    badge = ""
    if cmd.restricted:
        who = ", ".join(cmd.limited_to) or "restricted"
        badge = f'<span class="help-badge" title="Not everyone can use this">{_esc(who)}</span>'
    return (
        f'<article class="help-cmd" id="{_esc(cmd.id)}" data-search="{_esc(_search_text(cmd))}">'
        f'<div class="help-cmd-tools">{badge}'
        f'<a class="help-anchor" href="#{_esc(cmd.id)}" aria-label="Link to {_esc(cmd.display)}">#</a></div>\n'
        f"{_md(cmd.markdown)}</article>\n"
    )


def _category(category: HelpCategory, commands: tuple[HelpCommand, ...]) -> str:
    guide = ""
    if category.guide:
        is_open = " open" if category.name == OPEN_GUIDE else ""
        guide = (f'<details class="help-guide"{is_open}><summary>Guide: {_esc(category.name)}</summary>\n'
                 f"{_md(category.guide)}</details>\n")
    body = "".join(_command(c) for c in commands)
    return (
        f'<section class="help-cat" id="{_esc(category.id)}">\n'
        f'<h2><a href="#{_esc(category.id)}">{_esc(category.name)}</a></h2>\n'
        f"{guide}{body}</section>\n"
    )


def _sidebar(groups: list[tuple[HelpCategory, tuple[HelpCommand, ...]]], shown: int) -> str:
    """The command sidebar: the filter box and every category's commands.

    On wide screens it stays beside the page; on narrow ones `help.js` makes it
    a drawer (`[commands]` in the top bar), and without scripts it sits above
    the list. Each category is a `<details>`, so it folds without scripts too.
    """
    cats = []
    for category, commands in groups:
        items = "".join(
            f'<li data-cmd="{_esc(c.id)}"><a href="#{_esc(c.id)}"{_RESTRICTED if c.restricted else ""}>'
            f"{_esc(c.display)}</a></li>"
            for c in commands
        )
        cats.append(
            f'<li class="side-cat" data-cat="{_esc(category.id)}"><details open>'
            f'<summary><a href="#{_esc(category.id)}">{_esc(category.name)}</a>'
            f' <span class="side-n">{len(commands)}</span></summary>'
            f"<ul>{items}</ul></details></li>"
        )
    return f"""    <aside class="help-side" id="help-side" aria-label="Commands">
        <div class="help-filter" id="help-filter-wrap" hidden>
            <input type="search" id="help-filter" placeholder="Filter (press /)"
                aria-label="Filter commands by name, alias or description" autocomplete="off" spellcheck="false">
            <span class="muted" id="help-count" aria-live="polite">{shown} commands</span>
        </div>
        <nav class="side-nav"><ul>
{chr(10).join(cats)}
        </ul></nav>
    </aside>
"""


def _timestamp(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ""


def help_page(page: HelpPage, *, show_all: bool) -> str:
    """The whole `/help` (or `/help/all`) page.

    Args:
        page: The command list.
        show_all: Whether to include the commands a plain viewer can't use.

    Returns:
        The page's HTML.
    """
    groups = [(c, c.visible(show_all)) for c in page.categories]
    groups = [(c, cmds) for c, cmds in groups if cmds]
    restricted = sum(1 for c in page.categories for cmd in c.commands if cmd.restricted)
    shown = sum(len(cmds) for _, cmds in groups)
    help_cmd = "/".join(f"<code>{_esc(p)}help &lt;command&gt;</code>" for p in page.prefixes)
    if show_all:
        scope = ('Showing every command, including the ones limited to mods, admins or the bot owner '
                 '(badged). <a href="/help">Show only the commands everyone can use</a>.')
        toggle = '<a href="/help" class="button">[everyone]</a>'
    else:
        scope = "Showing the commands everyone can use."
        if restricted:
            scope += f' <a href="/help/all">Show all, with {restricted} mod and admin commands</a>.'
        toggle = '<a href="/help/all" class="button">[all]</a>' if restricted else ""
    title = "Bot commands (all)" if show_all else "Bot commands"
    updated = _timestamp(page.updated_at)
    stamp = f"Updated {updated} UTC. " if updated else ""
    body = "".join(_category(c, cmds) for c, cmds in groups)
    return f"""{_head(title, scripts=True)}
<body class="help-page">
    <div class="top-bar-hover">
        <div class="top-bar single-line">
            <div class="left item-title-wrap"><span class="item-title">{_esc(title)}</span></div>
            <div class="right">
                <button type="button" class="button" id="side-toggle" aria-controls="help-side"
                    aria-expanded="false" hidden>[commands]</button>
                {toggle}
                <button type="button" class="button" id="copy-link" hidden>[copy url]</button>
            </div>
        </div>
    </div>
{_sidebar(groups, shown)}
    <main class="markdown-content doc help" id="doc">
        <h1>{_esc(title)}</h1>
        <p>Type these in a town's Twitch chat. {help_cmd} in chat gives a command's usage in one line.</p>
        <p class="muted help-scope">{scope}</p>
        <p class="muted" id="help-empty" hidden>No commands match.</p>
{body}
        <p class="muted page-note">{stamp}The list comes from the bot's running commands.</p>
    </main>
</body>

</html>
"""


def help_missing_page() -> str:
    """The page when the bot hasn't saved a command list yet."""
    return f"""{_head("Bot commands", scripts=False)}
<body>
    <div class="top-bar-hover">
        <div class="top-bar single-line">
            <div class="left item-title-wrap"><span>Bot commands</span></div>
            <div class="right"><a href="/" class="button">[home]</a></div>
        </div>
    </div>
    <main class="simple-page">
        <h1>Not available yet</h1>
        <p>The bot hasn't saved its command list. Try again in a minute, or use <code>!help &lt;command&gt;</code>
        in chat.</p>
    </main>
</body>

</html>
"""
