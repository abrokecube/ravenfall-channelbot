"""Argument parsing and validation for the command translation layer.

Everything here is synchronous and offline: item names resolve through
`ravenpy.search_item` with the same score threshold as `bot/gifting.py:get_item`
(patch it the way `tests/test_gifting.py` does), and anything that does not
validate raises `CommandRefused` with a short message for the chatter.
"""

from __future__ import annotations

import re

from ravenpy import ravenpy

from bot.gamecommands.base import CommandRefused

# An item name must score at least this against ravenpy's fuzzy search,
# exactly like bot/gifting.py's get_item.
ITEM_MATCH_SCORE = 85

# Caps on positive-int arguments, all far above anything a player means but far
# below anything that could be mistaken for a smuggled payload.
MAX_TASK_LEVEL = 999          # !train's stop-at level (the game's top level)
MAX_SCROLL_COUNT = 100        # exp scrolls at once (the game's own default limit)
MAX_CRAFT_COUNT = 100_000     # craft/brew/cook amount (the game allows 50M)
MAX_ITEM_COUNT = 100_000      # items per gift or send
MAX_COIN_COUNT = 1_000_000_000  # coins per gift

# A Twitch login / character name.
PLAYER_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,25}$")

# One word of a pass-through query: a skill, an item word, an island, a tower
# part, a loot filter, a chain name. No spaces or symbols the game would split
# on, no control characters, no Unicode look-alikes.
WORD_RE = re.compile(r"^[A-Za-z0-9_'\-]{1,30}$")

# Where a whole query is passed through for the game to parse (its own parsers
# split on spaces and match whole words): each word must be a plain word.
MAX_QUERY_WORDS = 8
MAX_QUERY_LENGTH = 60

# The islands the game's ferry and travel handlers know. Islands.Find
# (IslandManager.cs) prefix-matches; we take the exact names only.
# "tower" is the islet at the foot of the tower, "mangrove" the banana island.
SAILABLE_ISLANDS = frozenset((
    "home", "away", "ironhill", "kyo", "heim", "atria", "eldara", "mangrove", "tower",
))
# Teleportation tomes only exist for the main islands (game TeleportToIsland.cs).
TELEPORT_ISLANDS = frozenset(("home", "away", "ironhill", "kyo", "heim", "atria", "eldara"))


def parse_count(word: str, maximum: int, what: str = "count") -> int:
    """A positive int with a cap; anything else is refused."""
    if not word.isdigit():
        raise CommandRefused(f"The {what} must be a positive number")
    value = int(word)
    if value < 1:
        raise CommandRefused(f"The {what} must be at least 1")
    if value > maximum:
        raise CommandRefused(f"The {what} can be at most {maximum:,}")
    return value


def resolve_item(words: list[str]) -> ravenpy.Item:
    """The canonical item for `words`, or a refusal.

    RavenBot hands the game whatever was typed and the game fuzzy-resolves it;
    we resolve here instead so the game always receives one unambiguous
    canonical item name (search score >= 85, as in bot/gifting.py).
    """
    query = " ".join(words)
    results = ravenpy.search_item(query, limit=1)
    if not results or results[0][1] < ITEM_MATCH_SCORE:
        raise CommandRefused(f"No item called '{query}'")
    return results[0][0]


def player_name(word: str) -> str:
    """`word` as a target character name (a leading @ is allowed and dropped)."""
    name = word[1:] if word.startswith("@") else word
    if not PLAYER_NAME_RE.match(name):
        raise CommandRefused(f"'{word}' is not a player name")
    return name


def check_query(words: list[str]) -> str:
    """Validate a pass-through query word by word and return it joined.

    Deliberate pass-throughs (!quest, !tower, the gem and pet commands...) send
    what the chatter typed and let the game parse it; the game's parsers only
    ever split on spaces and match whole words, so plain short words are safe.
    """
    if len(words) > MAX_QUERY_WORDS:
        raise CommandRefused("Too many words after the command")
    for word in words:
        if not WORD_RE.match(word):
            raise CommandRefused(f"'{word}' is not something the game understands")
    query = " ".join(words)
    if len(query) > MAX_QUERY_LENGTH:
        raise CommandRefused("That is too long for the game")
    return query


def selector_or_none(words: list[str]) -> str | None:
    """A read-only command's optional target (a skill, an item, a filter), or None."""
    if not words:
        return None
    return check_query(words)


def split_count(words: list[str], maximum: int, what: str = "count") -> tuple[list[str], int]:
    """Split an optional leading or trailing count off `words`.

    The game's item queries take the amount before or after the item name
    (ItemResolver.ResolveTradeQuery walks the tokens from the end), so both
    "!gift bob 5 rune sword" and "!gift bob rune sword 5" are amount 5.
    """
    if len(words) >= 2 and words[0].isdigit():
        return words[1:], parse_count(words[0], maximum, what)
    if len(words) >= 2 and words[-1].isdigit():
        return words[:-1], parse_count(words[-1], maximum, what)
    return words, 1
