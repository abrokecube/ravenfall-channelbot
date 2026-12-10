"""The bot's command list (`!help`) as HTML: `/help` and `/help/all`.

The bot saves the list as `help.json` (`bot/helppage.py`). `/help` shows the
commands every viewer can use and `/help/all` adds the mod, admin and owner
ones with a badge. Each command has an anchor (`/help#stock`) that `!help
<command>` links to, and `static/help.js` adds a filter box. Every block is
Markdown from the bot, rendered like an `!ask` document (no raw HTML).
"""

from __future__ import annotations

import html
from datetime import datetime

from bot.helppage import HelpCategory, HelpCommand, HelpPage
from web.doc_render import render_markdown

# Bump when the HTML output changes, so cached pages and ETags change too.
HELP_RENDER_VERSION = 1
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


def _toc(groups: list[tuple[HelpCategory, tuple[HelpCommand, ...]]]) -> str:
    rows = []
    for category, commands in groups:
        # Commas come from help.css, so filtered-out commands leave none behind.
        links = "".join(
            f'<span class="toc-cmd" data-cmd="{_esc(c.id)}"><a href="#{_esc(c.id)}"'
            f'{_RESTRICTED if c.restricted else ""}><code>{_esc(c.display)}</code></a></span>'
            for c in commands
        )
        rows.append(f'<li data-cat="{_esc(category.id)}"><a href="#{_esc(category.id)}"><strong>'
                    f"{_esc(category.name)}</strong></a>: {links}</li>")
    return '<nav class="help-toc" aria-label="Commands by category"><ul>\n' + "\n".join(rows) + "\n</ul></nav>\n"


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
<body>
    <div class="top-bar-hover">
        <div class="top-bar single-line">
            <div class="left item-title-wrap"><span class="item-title">{_esc(title)}</span></div>
            <div class="right">
                {toggle}
                <button type="button" class="button" id="copy-link" hidden>[copy url]</button>
            </div>
        </div>
    </div>
    <main class="markdown-content doc help" id="doc">
        <h1>{_esc(title)}</h1>
        <p>Type these in a town's Twitch chat. {help_cmd} in chat gives a command's usage in one line.</p>
        <p class="muted help-scope">{scope}</p>
        <div class="help-filter" id="help-filter-wrap" hidden>
            <input type="search" id="help-filter" placeholder="Filter: name, alias or description"
                aria-label="Filter commands" autocomplete="off" spellcheck="false">
            <span class="muted" id="help-count" aria-live="polite">{shown} commands</span>
        </div>
{_toc(groups)}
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
