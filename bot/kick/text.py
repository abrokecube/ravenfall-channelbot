"""Splitting a chat message to fit Kick's two limits.

Kick counts user-perceived characters (grapheme clusters), so an emoji made of seven code points
is one. The rules here are Unicode's (UAX #29), without the rare ones: "prepend" characters, and
Indic conjuncts, which newer Unicode versions join and older ones don't. Both make us count too
many characters, never too few.
"""

from __future__ import annotations

import re
import unicodedata

MAX_CHARS = 500  # grapheme clusters
MAX_BYTES = 2048  # UTF-8

_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]+")
_ZWJ = "\u200d"
_COMMAND_GUARD = "\u00b7 "  # before a later part that would otherwise be a command


def _extends(ch: str) -> bool:
    """Whether the character belongs to the one before it."""
    if ch < "\u0300":
        return False
    return (
        ch in "\u200c\u200d\uff9e\uff9f\u0e33\u0eb3"
        or "\U0001f3fb" <= ch <= "\U0001f3ff"  # skin tones
        or "\U000e0020" <= ch <= "\U000e007f"  # the letters of Scotland's flag
        or unicodedata.category(ch) in ("Mn", "Me", "Mc")
    )


def _pictographic(ch: str) -> bool:
    return (
        "\U0001f000" <= ch <= "\U0001faff" and not "\U0001f1e6" <= ch <= "\U0001f1ff"
        or "\u2190" <= ch <= "\u2bff" or ch in "\u00a9\u00ae\u203c\u2049\u2122\u2139\u3030\u303d\u3297\u3299"
    )


def _regional(ch: str) -> bool:
    return "\U0001f1e6" <= ch <= "\U0001f1ff"


def _hangul(ch: str) -> str:
    """L, V, T, LV or LVT, "" for anything else."""
    if "\uac00" <= ch <= "\ud7a3":
        return "LV" if (ord(ch) - 0xAC00) % 28 == 0 else "LVT"
    if "\u1100" <= ch <= "\u115f" or "\ua960" <= ch <= "\ua97c":
        return "L"
    if "\u1160" <= ch <= "\u11a7" or "\ud7b0" <= ch <= "\ud7c6":
        return "V"
    if "\u11a8" <= ch <= "\u11ff" or "\ud7cb" <= ch <= "\ud7fb":
        return "T"
    return ""


_HANGUL_JOINS = {
    "L": ("L", "V", "LV", "LVT"), "LV": ("V", "T"), "V": ("V", "T"), "LVT": ("T",), "T": ("T",),
}


def _joins(cluster: str, ch: str) -> bool:
    last = cluster[-1]
    if last == "\r" and ch == "\n":
        return True
    if unicodedata.category(last) == "Cc":
        return False
    if _extends(ch):
        return True
    if last == _ZWJ:
        return _pictographic(cluster[0]) and _pictographic(ch)
    if _regional(ch):
        return len(cluster) == 1 and _regional(last)
    return _hangul(ch) in _HANGUL_JOINS.get(_hangul(last), ())


def graphemes(text: str) -> list[str]:
    """The text's user-perceived characters."""
    clusters: list[str] = []
    for ch in text:
        if clusters and _joins(clusters[-1], ch):
            clusters[-1] += ch
        else:
            clusters.append(ch)
    return clusters


def clean(text: str) -> str:
    """The text on one line, without what can't be sent (control characters, half surrogate pairs)."""
    text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return _CONTROL.sub(" ", text).strip()


def _fitting(clusters: list[str], max_bytes: int) -> list[str]:
    """Breaks up a "character" that alone is over the byte limit (a letter under hundreds of accents)."""
    out: list[str] = []
    for cluster in clusters:
        if len(cluster.encode("utf-8")) <= max_bytes:
            out.append(cluster)
        else:
            out.extend(cluster)
    return out


def split_message(text: str, max_chars: int = MAX_CHARS, max_bytes: int = MAX_BYTES) -> list[str]:
    """The text as messages that each fit, cut between words where it can. Empty for a blank text.

    The official RavenBot runs commands from every account, the bot's too. Whoever writes the text
    sees to its start, but only this knows where a later part starts, so none starts with a `!` or `?`.
    """
    clusters = _fitting(graphemes(clean(text)), max_bytes)
    parts: list[str] = []
    start = 0
    while start < len(clusters):
        if clusters[start] == " ":
            start += 1
            continue
        guard = _COMMAND_GUARD if parts and clusters[start][0] in "!?" and max_chars > len(_COMMAND_GUARD) else ""
        end, size, space = start, len(guard.encode("utf-8")), 0
        while end < len(clusters) and end - start < max_chars - len(guard):
            size += len(clusters[end].encode("utf-8"))
            if size > max_bytes:
                break
            if clusters[end] == " ":
                space = end
            end += 1
        # A space right after the last character that fits is as good a place to cut
        if end < len(clusters) and clusters[end] != " " and space:
            end = space
        end = max(end, start + 1)
        parts.append(guard + "".join(clusters[start:end]).rstrip(" "))
        start = end
    return parts
