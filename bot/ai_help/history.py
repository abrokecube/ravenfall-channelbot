"""Short-term chat history per channel, so `!ask` can follow up on what was just said.

Kept in memory only: a few hundred recent lines per channel, dropped after a
while. Every Twitch message is kept, including commands, game output and the
bot's own lines. Only the Chat Orchestrator sees it, fenced as untrusted context.
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

from bot.ai_help.sanitize import INVISIBLE

MAX_TEXT_CHARS = 500

_FENCE = re.compile(r"<{3,}|>{3,}")


@dataclass(frozen=True)
class ChatEntry:
    """One remembered chat line.

    Attributes:
        author: The sender's Twitch login, or "bot" for the helper's own replies.
        text: The cleaned message text.
        timestamp: Wall-clock seconds (`time.time()`) when it was seen.
        reply_to: For bot replies, the login it answered.
        message_id: The Twitch message id, if known.
        is_bot: Whether this is one of the AI helper's own replies.
    """

    author: str
    text: str
    timestamp: float
    reply_to: str | None = None
    message_id: str | None = None
    is_bot: bool = False


def clean_text(text: str, max_chars: int = MAX_TEXT_CHARS) -> str:
    """Collapses whitespace, drops invisible padding and fence markers, and caps the length.

    Args:
        text: The raw message.
        max_chars: The most characters to keep.

    Returns:
        The cleaned text, ending with "…" if it was cut.
    """
    text = " ".join(text.replace(INVISIBLE, "").split())
    text = _FENCE.sub(lambda m: m.group(0)[0], text)
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


class ChatHistory:
    """Recent chat lines per channel, bounded by count, age and characters.

    Safe across threads.

    Args:
        max_messages: Lines kept per channel. 0 turns history off.
        max_age_seconds: Lines older than this are dropped.
        max_chars: Approximate character budget for a snapshot (0 disables it).
        clock: Wall-clock time source, replaceable in tests.
    """

    def __init__(
        self,
        max_messages: int = 200,
        max_age_seconds: float = 600,
        max_chars: int = 12000,
        clock: Callable[[], float] = time.time,
    ):
        self.max_messages = max(0, max_messages)
        self.max_age_seconds = max_age_seconds
        self.max_chars = max(0, max_chars)
        self.clock = clock
        self._channels: dict[str, deque[ChatEntry]] = {}
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        """Whether anything is kept at all."""
        return self.max_messages > 0

    def _prune(self, entries: deque[ChatEntry], now: float) -> None:
        while entries and now - entries[0].timestamp > self.max_age_seconds:
            __ = entries.popleft()

    def _fit(self, entries: list[ChatEntry]) -> list[ChatEntry]:
        """The newest entries that fit in the character budget, oldest first."""
        if self.max_chars <= 0:
            return entries
        kept: list[ChatEntry] = []
        used = 0
        for entry in reversed(entries):
            cost = len(entry.author) + len(entry.text) + 24
            if kept and used + cost > self.max_chars:
                break
            kept.append(entry)
            used += cost
        kept.reverse()
        return kept

    def add(
        self,
        channel_id: str,
        author: str,
        text: str,
        *,
        reply_to: str | None = None,
        message_id: str | None = None,
        is_bot: bool = False,
        timestamp: float | None = None,
    ) -> ChatEntry | None:
        """Remembers one line.

        Args:
            channel_id: The channel it was said in.
            author: Who said it.
            text: What was said; cleaned and capped here.
            reply_to: For bot replies, who it answered.
            message_id: The Twitch message id.
            is_bot: Whether the bot posted it (an `!ask` reply or any other line from its account).
            timestamp: When; now if None.

        Returns:
            The stored entry, or None if history is off or the text is empty.
        """
        if not self.enabled:
            return None
        cleaned = clean_text(text)
        if not cleaned:
            return None
        now = self.clock()
        entry = ChatEntry(author, cleaned, now if timestamp is None else timestamp, reply_to, message_id, is_bot)
        with self._lock:
            entries = self._channels.setdefault(str(channel_id), deque(maxlen=self.max_messages))
            entries.append(entry)
            self._prune(entries, now)
        return entry

    def snapshot(self, channel_id: str, *, exclude_message_id: str | None = None) -> list[ChatEntry]:
        """The channel's live lines, oldest first.

        Args:
            channel_id: The channel.
            exclude_message_id: A message to leave out, e.g. the `!ask` being answered.

        Returns:
            The entries within the age and character limits.
        """
        if not self.enabled:
            return []
        with self._lock:
            entries = self._channels.get(str(channel_id))
            if not entries:
                return []
            self._prune(entries, self.clock())
            selected = [e for e in entries if exclude_message_id is None or e.message_id != exclude_message_id]
        return self._fit(selected)


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s ago"
    return f"{seconds // 60}m ago"


def format_history(entries: list[ChatEntry], now: float) -> str:
    """Renders entries as `[1m ago] user: text` lines, bot replies as `bot (to user): text`.

    Args:
        entries: Oldest first.
        now: The current wall-clock time.

    Returns:
        One line per entry.
    """
    lines = []
    for e in entries:
        who = f"bot (to {e.reply_to})" if e.is_bot and e.reply_to else ("bot" if e.is_bot else e.author)
        lines.append(f"[{_age(now - e.timestamp)}] {who}: {e.text}")
    return "\n".join(lines)
