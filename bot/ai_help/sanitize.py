"""Makes model text safe to post in Twitch chat.

Twitch counts a message's length in UTF-16 code units, and `\\U000e0000` (the
invisible tag character `utils/utils.py:unping` uses) is a surrogate pair worth two
of them, so every budget here is in UTF-16 units, as in `utils/strutils.py`.

`sanitize()`:

1. Strips Markdown (`utils/strutils.py:strip_markdown`), collapses whitespace
   and strips leading `/` and `.`, so the text can't be a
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

from utils.strutils import strip_markdown, truncate_by_bytes

INVISIBLE = "\U000e0000"
TWITCH_MAX_MESSAGE = 500
AI_PREFIX = "[AI] "
# What's left of a Twitch message once `AI_PREFIX` is added in front.
AI_MAX_MESSAGE = TWITCH_MAX_MESSAGE - len(AI_PREFIX)

_AT_WORD = re.compile(r"(?<![\w@])@(\w+)")
_LEADING_JUNK = re.compile(r"^[\s/.]+")
_PARAGRAPH_BREAK = re.compile(r"\r?\n[ \t]*\r?\n+")


def utf16_len(text: str) -> int:
    """The length Twitch sees: UTF-16 code units, so an emoji or `\\U000e0000` counts as 2."""
    return len(text.encode("utf-16-le")) // 2


def reply_budget(username: str) -> int:
    """UTF-16 units left for a message that starts with `@username `."""
    return AI_MAX_MESSAGE - len(username) - 2


def with_ai_prefix(text: str) -> str:
    """`text` with `AI_PREFIX` in front, once. Empty text stays empty."""
    if not text or text.startswith(AI_PREFIX):
        return text
    return AI_PREFIX + text


def _clean_paragraph(text: str) -> str:
    text = " ".join(text.split())
    return _LEADING_JUNK.sub("", text)


def _clean(text: str) -> str:
    return _clean_paragraph(strip_markdown(text))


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
    return cut.rstrip(" .,;:-") + "…"


def _find_split_point(text: str, max_prefix_len: int) -> int:
    """Pick the best split index <= max_prefix_len: sentence boundary first, then word boundary."""
    window = text[: max_prefix_len + 1]
    best_sentence = -1
    for sep in (". ", "! ", "? "):
        idx = window.rfind(sep)
        if idx > best_sentence:
            best_sentence = idx
    if best_sentence >= max_prefix_len // 3:
        return best_sentence + 1
    space = window.rfind(" ")
    if space > 0:
        return space
    return max_prefix_len


def split_for_chat(
    text: str,
    first_budget: int = AI_MAX_MESSAGE,
    *,
    continuation_budget: int = AI_MAX_MESSAGE,
    max_parts: int = 2,
    rng: random.Random | None = None,
) -> list[str] | None:
    """Sanitize and split `text` into at most `max_parts` Twitch messages without truncating.

    When `max_parts >= 2` and `text` contains an intentional blank-line paragraph break
    (`\\n\\n`), honors it so the first paragraph posts in message 1 and the remaining
    paragraph(s) post in message 2 (when both fit their budgets). Otherwise fits into
    one message when possible, or splits at a sentence boundary (`. `, `! `, `? `) and
    falls back to a word boundary. Returns `None` when the text cannot fit cleanly.

    Args:
        text: Text written by a model.
        first_budget: UTF-16 code-unit budget for the first message.
        continuation_budget: UTF-16 code-unit budget for follow-up messages.
        max_parts: Maximum number of chat messages allowed (1 or 2).
        rng: Optional random source for invisible-character sprinkling.

    Returns:
        A list of 1..`max_parts` sanitized messages, `[]` if empty, or `None` on overflow.
    """
    rng = rng or random.Random()
    stripped = strip_markdown(text)
    if max_parts >= 2 and first_budget > 1:
        paragraphs = [p for p in (_clean_paragraph(chunk) for chunk in _PARAGRAPH_BREAK.split(stripped)) if p]
        if len(paragraphs) >= 2:
            head = paragraphs[0]
            tail = " ".join(paragraphs[1:])
            part1 = _decorate(head, rng)
            part2 = _decorate(tail, rng)
            if utf16_len(part1) <= first_budget and utf16_len(part2) <= continuation_budget:
                return [part1, part2]
    plain = _clean_paragraph(stripped)
    if not plain:
        return []
    one = _decorate(plain, rng)
    if utf16_len(one) <= first_budget:
        return [one]
    if max_parts < 2 or first_budget <= 1:
        return None
    limit = min(len(plain) - 1, first_budget)
    while limit > 0:
        cut = _find_split_point(plain, limit)
        head = plain[:cut].strip()
        tail = plain[cut:].strip()
        if not head or not tail:
            return None
        part1 = _decorate(head, rng)
        size1 = utf16_len(part1)
        if size1 <= first_budget:
            part2 = _decorate(tail, rng)
            if utf16_len(part2) <= continuation_budget:
                return [part1, part2]
            return None
        next_limit = min(cut - 1, len(head) - (size1 - first_budget) - 1)
        if next_limit >= limit:
            next_limit = limit - 1
        limit = next_limit
    return None


def sanitize(text: str, budget: int = AI_MAX_MESSAGE, *, rng: random.Random | None = None) -> str:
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
