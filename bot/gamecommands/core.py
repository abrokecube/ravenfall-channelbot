"""`translate()`: chat text in, game message out, behind the allowlist.

The registry is built once from `bot/gamecommands/table.py`. A command word
that is not in it is refused as unknown; a command without a handler is
refused as not allowed; a command with a handler runs it, and the handler
enforces its own form table (`bot/gamecommands/handlers.py`), refusing
denied forms as "not allowed" and words the game would not act on as unknown
subcommands. The allowlist fails closed: nothing is passed through that the
table does not name.
"""

from __future__ import annotations

from bot.gamecommands.base import CommandRefused, CommandSpec, GameCommand, TranslateContext
from bot.gamecommands.table import SPECS

# alias (lowercase, no "!") -> spec. Aliases are unique; core tests assert it.
REGISTRY: dict[str, CommandSpec] = {
    alias: spec for spec in SPECS for alias in spec.aliases
}


def translate(text: str, ctx: TranslateContext) -> GameCommand:
    """Translate one chat line ("!train fishing 90") into the game message for it.

    Raises:
        CommandRefused: When the command is unknown, not allowed by the
            allowlist, or its arguments do not validate. `str(e)` is short
            enough to post in Twitch chat.
    """
    words = text.split()
    if not words:
        raise CommandRefused("No command given")

    name = words[0].lower()
    if name.startswith("!"):
        name = name[1:]
    if not name:
        raise CommandRefused("No command given")

    spec = REGISTRY.get(name)
    if spec is None:
        raise CommandRefused(f"!{name} is not a Ravenfall command")
    if spec.handler is None:
        # Denied or undecided, with no allowed form to pick out.
        raise CommandRefused(f"!{name} is not allowed")
    return spec.handler(name, words[1:], ctx)


def describe_registry() -> list[tuple[str, str, str, str]]:
    """Every alias with its state and identifier, for docs and tests.

    Returns rows of (alias, state, identifier, note); the identifier is the
    main one the command sends, "?" for families that send several.
    """
    rows: list[tuple[str, str, str, str]] = []
    for spec in SPECS:
        for alias in spec.aliases:
            rows.append((alias, spec.state, spec.identifier or "?", spec.note))
    return rows
