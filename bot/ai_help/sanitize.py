"""Makes model text safe to post in Twitch chat.

Twitch counts a message's length in UTF-16 code units, and `\\U000e0000` (the
invisible tag character `utils/utils.py:unping` uses) is a surrogate pair worth two
of them, so every budget here is in UTF-16 units, as in `utils/strutils.py`.

`sanitize()`:

1. Collapses whitespace and strips leading `/` and `.`, so the text can't be a
   Twitch slash command.
2. Puts `\\U000e0000` inside every `@word`, so the model can't ping anyone.
3. If the text starts with a symbol (`!`, `#`, `>`...), wraps that symbol in
   `\\U000e0000` and sprinkles a few more through the rest, so the reply can't
   trigger another chat bot.
4. Shortens the text at a word until the result fits the budget.
"""

from __future__ import annotations

import random
import re

from utils.strutils import truncate_by_bytes

INVISIBLE = "\U000e0000"
TWITCH_MAX_MESSAGE = 500

_AT_WORD = re.compile(r"(?<![\w@])@(\w+)")
_LEADING_JUNK = re.compile(r"^[\s/.]+")


def utf16_len(text: str) -> int:
    """The length Twitch sees: UTF-16 code units, so an emoji or `\\U000e0000` counts as 2."""
    return len(text.encode("utf-16-le")) // 2


def reply_budget(username: str) -> int:
    """UTF-16 units left for a message that starts with `@username `."""
    return TWITCH_MAX_MESSAGE - len(username) - 2


def _clean(text: str) -> str:
    text = " ".join(text.split())
    return _LEADING_JUNK.sub("", text)


def _unping_word(match: re.Match[str]) -> str:
    name = match.group(1)
    if len(name) >= 4:
        name = f"{name[:-2]}{INVISIBLE}{name[-2:]}"
    return f"@{INVISIBLE}{name}"


def unping_mentions(text: str) -> str:
    """Puts `\\U000e0000` after the `@` of every `@word`, and inside longer names."""
    return _AT_WORD.sub(_unping_word, text)


def _insertion_points(text: str) -> list[int]:
    """Positions between two letters of a plain word: never inside a link or a mention."""
    points: list[int] = []
    pos = 0
    for word in text.split(" "):
        plain = "/" not in word and "." not in word.rstrip(".,!?;:") and INVISIBLE not in word
        if plain:
            points.extend(pos + i for i in range(1, len(word)) if word[i - 1].isalnum() and word[i].isalnum())
        pos += len(word) + 1
    return points


def _insert_randomly(text: str, rng: random.Random) -> str:
    points = _insertion_points(text)
    if not points:
        return text
    count = min(len(points), max(1, min(6, len(text) // 60)))
    for point in sorted(rng.sample(points, count), reverse=True):
        text = text[:point] + INVISIBLE + text[point:]
    return text


def _decorate(text: str, rng: random.Random) -> str:
    text = unping_mentions(text)
    if text and not text[0].isalnum():
        return f"{INVISIBLE}{text[0]}{INVISIBLE}{_insert_randomly(text[1:], rng)}"
    return text


def _shorten(text: str, max_chars: int) -> str:
    if max_chars <= 1:
        return ""
    cut = text[: max_chars - 1]
    space = cut.rfind(" ")
    if space > max_chars // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:-") + "…"


def sanitize(text: str, budget: int = TWITCH_MAX_MESSAGE, *, rng: random.Random | None = None) -> str:
    """Makes `text` safe to post and fits it in `budget` UTF-16 units.

    Args:
        text: Text written by a model.
        budget: The most UTF-16 code units the result may take.
        rng: The random source for the invisible characters; tests pass a seeded one.

    Returns:
        The sanitized text, or "" if nothing is left.
    """
    rng = rng or random.Random()
    plain = _clean(text)
    if len(plain) > budget:
        plain = _shorten(plain, budget)
    while plain:
        out = _decorate(plain, rng)
        size = utf16_len(out)
        if size <= budget:
            return out
        shorter = _shorten(plain, len(plain) - (size - budget) - 1)
        if not shorter or len(shorter) >= len(plain):
            return truncate_by_bytes(out, budget * 2)
        plain = shorter
    return ""


def with_mention(username: str, text: str, *, rng: random.Random | None = None) -> str:
    """`@username` followed by the sanitized text, within one Twitch message.

    The mention is added after sanitizing, so it is the only ping in the message.
    """
    body = sanitize(text, reply_budget(username), rng=rng)
    return f"@{username} {body}".rstrip()
