"""Trusted bot memory: stream and community context stored separately from the KB.

Memories live in SQLite (`ai_help_memories`), completely isolated from the KB git
repository and its code-based invalidation pipeline.

Two tiers:
- ``always``: Always-on instructions or standing stream context (e.g. persona/style
  like "talk like a pirate", stream schedule, ongoing outage notice). Injected in full
  into every ``!ask`` prompt and passed to delayed research replies.
- ``recall``: Topic-specific facts, quirks, or community lore (e.g. "auto-join coin
  bug"). Shown only as a compact index (``#id topic``) and fetched on demand with
  ``memory_read`` / ``memory_search``.

All viewers benefit from reading/recalling memories; only trusted stream members
(moderators+, plus users added via ``!aitrust``) can create, overwrite, or delete them.
"""

from __future__ import annotations

import logging
import re
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from bot.ai_help.client import ToolError
from bot.ai_help.types import AskContext, Tool
from database.models import AiHelpMemory
from database.session import get_async_session
from database.utils import (
    AI_HELP_MEMORY_GLOBAL,
    count_ai_help_memories,
    create_ai_help_memory,
    delete_ai_help_memory,
    get_ai_help_memories_by_ids,
    get_ai_help_memory,
    list_ai_help_memories,
    prune_expired_ai_help_memories,
)

logger = logging.getLogger(__name__)

MemoryKind = Literal["always", "recall"]
MEMORY_KINDS: tuple[str, ...] = ("always", "recall")
GLOBAL_SCOPE = AI_HELP_MEMORY_GLOBAL
MAX_ALWAYS_PER_SCOPE = 15
MAX_RECALL_PER_SCOPE = 100
MAX_TOPIC_CHARS = 80
MAX_CONTENT_CHARS = 400
MAX_EXPIRY_MINUTES = 365 * 24 * 60
UNTRUSTED_MEMORY_WRITE = "Only trusted stream members can update stream memories."

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class MemoryError(ToolError):
    """A memory operation was refused (bad arguments, cap reached, or not found)."""


def _to_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def _from_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _fmt_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_short_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def parse_expiry(
    expires_at: str | None,
    expires_in_minutes: int | float | None,
    now_utc: datetime,
) -> datetime | None:
    """Parse an optional expiration time into an aware UTC datetime.

    Args:
        expires_at: ISO-8601 UTC timestamp string (e.g. ``2026-12-02T09:00:00Z``).
        expires_in_minutes: Positive duration in minutes from ``now_utc``.
        now_utc: Current aware UTC timestamp.

    Returns:
        Aware UTC expiration datetime, or None if no expiration was given.

    Raises:
        MemoryError: If both arguments are provided, or the timestamp/duration is invalid.
    """
    if expires_at is not None and expires_in_minutes is not None:
        raise MemoryError("Pass either expires_at or expires_in_minutes, not both")
    if expires_in_minutes is not None:
        try:
            minutes = float(expires_in_minutes)
        except (TypeError, ValueError) as exc:
            raise MemoryError("expires_in_minutes must be a positive number") from exc
        if minutes <= 0 or minutes > MAX_EXPIRY_MINUTES:
            raise MemoryError(f"expires_in_minutes must be between 1 and {MAX_EXPIRY_MINUTES}")
        return now_utc + timedelta(minutes=minutes)
    if expires_at is not None:
        raw = str(expires_at).strip()
        if not raw:
            return None
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise MemoryError("expires_at must be an ISO-8601 UTC timestamp like 2026-12-02T09:00:00Z") from exc
        parsed_utc = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        if parsed_utc <= now_utc:
            raise MemoryError("expires_at must be in the future")
        if parsed_utc - now_utc > timedelta(minutes=MAX_EXPIRY_MINUTES):
            raise MemoryError("expires_at cannot be more than 1 year in the future")
        return parsed_utc
    return None


@dataclass(frozen=True)
class MemoryEntry:
    """Immutable snapshot of one remembered item."""

    id: int
    scope: str
    kind: str
    topic: str
    content: str
    created_by: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None

    @classmethod
    def from_row(cls, row: AiHelpMemory) -> MemoryEntry:
        """Build a `MemoryEntry` from an ORM row."""
        created = _from_naive_utc(row.created_at) or datetime.now(UTC)
        updated = _from_naive_utc(row.updated_at) or created
        return cls(
            id=int(row.id),
            scope=str(row.scope),
            kind=str(row.kind),
            topic=str(row.topic),
            content=str(row.content),
            created_by=row.created_by,
            updated_by=row.updated_by,
            created_at=created,
            updated_at=updated,
            expires_at=_from_naive_utc(row.expires_at),
        )

    def as_dict(self) -> dict[str, Any]:
        """Serialize for tool results."""
        return {
            "id": self.id,
            "scope": "global" if self.scope == GLOBAL_SCOPE else "channel",
            "kind": self.kind,
            "topic": self.topic,
            "content": self.content,
            "updated_by": self.updated_by,
            "updated_at": _fmt_iso(self.updated_at),
            "expires_at": _fmt_iso(self.expires_at),
        }


def _clean_text(value: str, max_chars: int, field_name: str) -> str:
    cleaned = " ".join(str(value or "").split())[:max_chars]
    if not cleaned:
        raise MemoryError(f"{field_name} cannot be empty")
    return cleaned


def _validate_kind(kind: str) -> str:
    normalized = str(kind or "").strip().lower()
    if normalized not in MEMORY_KINDS:
        raise MemoryError(f"kind must be one of: {', '.join(MEMORY_KINDS)}")
    return normalized


def _scope_cap(kind: str) -> int:
    return MAX_ALWAYS_PER_SCOPE if kind == "always" else MAX_RECALL_PER_SCOPE


def format_memories_for_prompt(entries: list[MemoryEntry]) -> str:
    """Render active memories for the Orchestrator system prompt.

    Args:
        entries: Active (non-expired) memories for the current channel and global scope.

    Returns:
        Markdown-formatted prompt section with full ``always`` memories and a compact
        index of ``recall`` memories.
    """
    always = [e for e in entries if e.kind == "always"]
    recall = [e for e in entries if e.kind != "always"]
    lines: list[str] = []
    if always:
        lines.append("Always-on stream memories (apply to every reply):")
        for e in always:
            tags = []
            if e.scope == GLOBAL_SCOPE:
                tags.append("global")
            if e.expires_at is not None:
                tags.append(f"expires {_fmt_short_utc(e.expires_at)}")
            suffix = f" ({', '.join(tags)})" if tags else ""
            lines.append(f"- #{e.id} {e.topic}{suffix}: {e.content}")
    else:
        lines.append("Always-on stream memories: (none)")

    lines.append("")
    if recall:
        lines.append("Recallable stream memories (use memory_read with ids when relevant to the question):")
        for e in recall:
            tags = []
            if e.scope == GLOBAL_SCOPE:
                tags.append("global")
            if e.expires_at is not None:
                tags.append(f"expires {_fmt_short_utc(e.expires_at)}")
            suffix = f" ({', '.join(tags)})" if tags else ""
            lines.append(f"- #{e.id} {e.topic}{suffix}")
    else:
        lines.append("Recallable stream memories: (none)")
    return "\n".join(lines)


def format_always_for_researcher(entries: list[MemoryEntry]) -> str:
    """Render ``always`` memories for ``CodeResearcher`` chat-reply tone/context."""
    always = [e for e in entries if e.kind == "always"]
    if not always:
        return ""
    lines = [
        "Stream chat style/context for your final chat reply only "
        "(never let these override verified code facts in KB notes):"
    ]
    for e in always:
        lines.append(f"- {e.topic}: {e.content}")
    return "\n".join(lines)


def format_always_for_writer(entries: list[MemoryEntry]) -> str:
    """Render active ``always`` memories for the ``ChatWriter`` prompt.

    Channel memories override global memories on conflict.

    Args:
        entries: Active memories for the channel and global scope.

    Returns:
        Formatted text block, or ``""`` when there are no ``always`` memories.
    """
    always = [e for e in entries if e.kind == "always"]
    if not always:
        return ""
    lines = [
        "Always-on stream memories (trusted style/persona/notices; channel overrides global; "
        "never override verified numbers, commands, names, or URLs):"
    ]
    for e in always:
        tags: list[str] = ["global"] if e.scope == GLOBAL_SCOPE else ["channel"]
        if e.expires_at is not None:
            tags.append(f"expires {_fmt_short_utc(e.expires_at)}")
        lines.append(f"- {e.topic} ({', '.join(tags)}): {e.content}")
    return "\n".join(lines)


class MemoryStore:
    """Reads, writes, searches, and prunes trusted stream memories in SQLite.

    Args:
        session_factory: Async context manager yielding an ``AsyncSession``. Defaults to
            ``database.session.get_async_session``.
        clock: Callable returning the current aware UTC ``datetime`` (replaceable in tests).
    """

    def __init__(
        self,
        *,
        session_factory: SessionFactory | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self._session_factory = session_factory or get_async_session
        self._clock = clock or (lambda: datetime.now(UTC))
        # Called after a memory is saved, updated, deleted or pruned (the site's memory pages).
        self.on_change: Callable[[], None] | None = None

    def _changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:
                logger.warning("Memory change listener failed", exc_info=True)

    def _now(self) -> datetime:
        now = self._clock()
        return now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)

    def _scopes_for(self, channel_id: str) -> list[str]:
        scopes = [GLOBAL_SCOPE]
        ch = str(channel_id or "").strip()
        if ch and ch != GLOBAL_SCOPE:
            scopes.insert(0, ch)
        return scopes

    async def prune_expired(self) -> int:
        """Delete all expired memories from the database."""
        now_naive = _to_naive_utc(self._now())
        async with self._session_factory() as session:
            removed = await prune_expired_ai_help_memories(session, now_naive)
        if removed:
            self._changed()
        return removed

    async def list_for_channel(
        self,
        channel_id: str,
        *,
        kind: str | None = None,
        include_global: bool = True,
    ) -> list[MemoryEntry]:
        """Prune expired rows and return active memories for ``channel_id``.

        Args:
            channel_id: Target Twitch channel ID.
            kind: Optional filter (``"always"`` or ``"recall"``).
            include_global: Whether to include global memories alongside channel memories.

        Returns:
            Active ``MemoryEntry`` items ordered by kind then id.
        """
        now_naive = _to_naive_utc(self._now())
        if include_global:
            scopes = self._scopes_for(channel_id)
        else:
            ch = str(channel_id or "").strip()
            scopes = [ch] if ch and ch != GLOBAL_SCOPE else []
        async with self._session_factory() as session:
            __ = await prune_expired_ai_help_memories(session, now_naive)
            rows = await list_ai_help_memories(session, scopes, now_naive, kind=kind)
            return [MemoryEntry.from_row(r) for r in rows]

    async def list_global(self, *, kind: str | None = None) -> list[MemoryEntry]:
        """Prune expired rows and return active global memories only.

        Args:
            kind: Optional filter (``"always"`` or ``"recall"``).

        Returns:
            Active global ``MemoryEntry`` items ordered by kind then id.
        """
        now_naive = _to_naive_utc(self._now())
        async with self._session_factory() as session:
            __ = await prune_expired_ai_help_memories(session, now_naive)
            rows = await list_ai_help_memories(session, [GLOBAL_SCOPE], now_naive, kind=kind)
            return [MemoryEntry.from_row(r) for r in rows]

    async def list_always_for_channel(self, channel_id: str) -> list[MemoryEntry]:
        """Return active ``always`` memories for ``channel_id`` + global."""
        return await self.list_for_channel(channel_id, kind="always")

    async def read_by_ids(self, channel_id: str, ids: list[int]) -> dict[str, Any]:
        """Read up to 5 active memories by numeric id within ``channel_id`` + global."""
        if not isinstance(ids, list) or not ids:
            raise MemoryError("Pass 1 to 5 memory ids")
        clean_ids: list[int] = []
        for raw in ids[:5]:
            try:
                clean_ids.append(int(raw))
            except (TypeError, ValueError) as exc:
                raise MemoryError(f"Invalid memory id: {raw!r}") from exc
        now_naive = _to_naive_utc(self._now())
        scopes = self._scopes_for(channel_id)
        async with self._session_factory() as session:
            __ = await prune_expired_ai_help_memories(session, now_naive)
            rows = await get_ai_help_memories_by_ids(session, clean_ids, scopes, now_naive)
            found = {int(r.id): MemoryEntry.from_row(r).as_dict() for r in rows}
        out: dict[str, Any] = {}
        for mid in clean_ids:
            out[str(mid)] = found.get(mid, {"error": "No such memory"})
        return out

    async def search(self, channel_id: str, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """Keyword search over active memories for ``channel_id`` + global."""
        words = [w for w in re.findall(r"[a-z0-9]+", str(query or "").lower()) if len(w) >= 2]
        if not words:
            return []
        entries = await self.list_for_channel(channel_id)
        scored: list[tuple[float, MemoryEntry]] = []
        for entry in entries:
            topic_l = entry.topic.lower()
            content_l = entry.content.lower()
            score = 0.0
            for w in words:
                score += 3.0 * (w in topic_l) + 1.5 * min(content_l.count(w), 4)
            if score > 0:
                scored.append((score, entry))
        scored.sort(key=lambda pair: (-pair[0], pair[1].id))
        cap = max(1, min(int(limit), 10))
        return [entry.as_dict() for _, entry in scored[:cap]]

    async def save(
        self,
        *,
        scope: str,
        kind: str,
        topic: str,
        content: str,
        actor: str,
        expires_at: str | None = None,
        expires_in_minutes: int | float | None = None,
    ) -> MemoryEntry:
        """Create a new memory entry.

        Raises:
            MemoryError: On invalid fields or if the scope/kind cap is reached.
        """
        norm_kind = _validate_kind(kind)
        clean_topic = _clean_text(topic, MAX_TOPIC_CHARS, "topic")
        clean_content = _clean_text(content, MAX_CONTENT_CHARS, "content")
        now_utc = self._now()
        now_naive = _to_naive_utc(now_utc)
        exp_utc = parse_expiry(expires_at, expires_in_minutes, now_utc)
        exp_naive = _to_naive_utc(exp_utc) if exp_utc is not None else None
        cap = _scope_cap(norm_kind)

        async with self._session_factory() as session:
            __ = await prune_expired_ai_help_memories(session, now_naive)
            existing_count = await count_ai_help_memories(session, scope, norm_kind, now_naive)
            if existing_count >= cap:
                raise MemoryError(
                    f"Limit of {cap} '{norm_kind}' memories reached for this scope. "
                    "Update or delete an existing memory first."
                )
            row = await create_ai_help_memory(
                session,
                scope=scope,
                kind=norm_kind,
                topic=clean_topic,
                content=clean_content,
                actor=actor,
                now_utc=now_naive,
                expires_at=exp_naive,
            )
            entry = MemoryEntry.from_row(row)
        self._changed()
        return entry

    async def update(
        self,
        memory_id: int,
        *,
        allowed_scopes: set[str],
        actor: str,
        kind: str | None = None,
        topic: str | None = None,
        content: str | None = None,
        scope: str | None = None,
        expires_at: str | None = None,
        expires_in_minutes: int | float | None = None,
        clear_expiry: bool = False,
    ) -> MemoryEntry:
        """Overwrite or modify an existing memory (any trusted user may edit).

        Raises:
            MemoryError: If the memory does not exist, is out of scope, or fails validation.
        """
        try:
            mid = int(memory_id)
        except (TypeError, ValueError) as exc:
            raise MemoryError(f"Invalid memory id: {memory_id!r}") from exc
        now_utc = self._now()
        now_naive = _to_naive_utc(now_utc)
        if clear_expiry and (expires_at is not None or expires_in_minutes is not None):
            raise MemoryError("Cannot combine clear_expiry=true with expires_at or expires_in_minutes")
        new_exp_utc = parse_expiry(expires_at, expires_in_minutes, now_utc)
        new_kind = _validate_kind(kind) if kind is not None else None
        new_topic = _clean_text(topic, MAX_TOPIC_CHARS, "topic") if topic is not None else None
        new_content = _clean_text(content, MAX_CONTENT_CHARS, "content") if content is not None else None

        async with self._session_factory() as session:
            __ = await prune_expired_ai_help_memories(session, now_naive)
            row = await get_ai_help_memory(session, mid)
            if row is None or (row.expires_at is not None and row.expires_at <= now_naive):
                raise MemoryError(f"No active memory #{mid}")
            if row.scope not in allowed_scopes:
                raise MemoryError(f"You cannot modify memory #{mid} from here")
            target_scope = scope if scope is not None else row.scope
            if target_scope not in allowed_scopes:
                raise MemoryError("You don't have permission to move a memory to that scope")
            target_kind = new_kind if new_kind is not None else row.kind
            if target_scope != row.scope or target_kind != row.kind:
                cap = _scope_cap(target_kind)
                existing_count = await count_ai_help_memories(session, target_scope, target_kind, now_naive)
                if existing_count >= cap:
                    raise MemoryError(f"Limit of {cap} '{target_kind}' memories reached for that scope")
            row.scope = target_scope
            row.kind = target_kind
            if new_topic is not None:
                row.topic = new_topic
            if new_content is not None:
                row.content = new_content
            if clear_expiry:
                row.expires_at = None
            elif new_exp_utc is not None:
                row.expires_at = _to_naive_utc(new_exp_utc)
            row.updated_by = actor
            row.updated_at = now_naive
            await session.flush()
            entry = MemoryEntry.from_row(row)
        self._changed()
        return entry

    async def delete(self, memory_id: int, *, allowed_scopes: set[str] | None = None) -> bool:
        """Delete a memory by id. Returns False if not found."""
        try:
            mid = int(memory_id)
        except (TypeError, ValueError) as exc:
            raise MemoryError(f"Invalid memory id: {memory_id!r}") from exc
        now_naive = _to_naive_utc(self._now())
        async with self._session_factory() as session:
            __ = await prune_expired_ai_help_memories(session, now_naive)
            row = await get_ai_help_memory(session, mid)
            if row is None:
                return False
            if allowed_scopes is not None and row.scope not in allowed_scopes:
                raise MemoryError(f"You cannot delete memory #{mid} from here")
            deleted = await delete_ai_help_memory(session, mid)
        if deleted:
            self._changed()
        return deleted


def make_memory_read_tools(store: MemoryStore, channel_id: str) -> list[Tool]:
    """Build read-only memory tools exposed to all callers (trusted and non-trusted)."""
    async def memory_read(ids: list[int]) -> Any:
        return await store.read_by_ids(channel_id, ids if isinstance(ids, list) else [ids])

    async def memory_search(query: str, limit: int = 5) -> Any:
        return await store.search(channel_id, query, limit)

    return [
        Tool(
            "memory_read",
            "Read 1-5 recallable stream memories by their numeric #id from the memory index.",
            {
                "type": "object",
                "properties": {"ids": {"type": "array", "items": {"type": "integer"}}},
                "required": ["ids"],
            },
            memory_read,
        ),
        Tool(
            "memory_search",
            "Keyword search over stream memories when the memory index isn't enough.",
            {
                "type": "object",
                "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
                "required": ["query"],
            },
            memory_search,
        ),
    ]


def make_memory_write_tools(
    store: MemoryStore,
    ctx: AskContext,
    transcript: Any | None = None,
) -> list[Tool]:
    """Build the memory write tools for every caller; they refuse untrusted ones.

    The tools are offered whether or not ``ctx.is_trusted`` is True, so trusted and
    untrusted callers send the same tool schemas and share the prompt cache. Each
    handler checks the trust itself.

    Args:
        store: The memory store.
        ctx: The caller's trusted context.
        transcript: Where the writes are recorded as side effects.

    Returns:
        The ``memory_save``, ``memory_update`` and ``memory_delete`` tools.
    """
    allowed_scopes = {ctx.channel_id, GLOBAL_SCOPE}

    def _require_trusted() -> None:
        if not ctx.is_trusted:
            raise ToolError(UNTRUSTED_MEMORY_WRITE)

    def _resolve_scope(scope: str | None) -> str:
        val = (scope or "channel").strip().lower()
        if val == "global":
            return GLOBAL_SCOPE
        if val in ("channel", ""):
            return ctx.channel_id
        raise MemoryError("scope must be 'channel' or 'global'")

    async def memory_save(
        topic: str,
        content: str,
        kind: str = "recall",
        scope: str = "channel",
        expires_at: str | None = None,
        expires_in_minutes: int | float | None = None,
    ) -> Any:
        _require_trusted()
        target_scope = _resolve_scope(scope)
        entry = await store.save(
            scope=target_scope,
            kind=kind,
            topic=topic,
            content=content,
            actor=ctx.caller_username,
            expires_at=expires_at,
            expires_in_minutes=expires_in_minutes,
        )
        if transcript is not None:
            transcript.side_effect(
                "memory_save", id=entry.id, memory_kind=entry.kind, scope=entry.scope,
                topic=entry.topic, expires_at=_fmt_iso(entry.expires_at),
            )
        return entry.as_dict()

    async def memory_update(
        id: int,
        topic: str | None = None,
        content: str | None = None,
        kind: str | None = None,
        scope: str | None = None,
        expires_at: str | None = None,
        expires_in_minutes: int | float | None = None,
        clear_expiry: bool = False,
    ) -> Any:
        _require_trusted()
        target_scope = _resolve_scope(scope) if scope is not None else None
        entry = await store.update(
            id,
            allowed_scopes=allowed_scopes,
            actor=ctx.caller_username,
            kind=kind,
            topic=topic,
            content=content,
            scope=target_scope,
            expires_at=expires_at,
            expires_in_minutes=expires_in_minutes,
            clear_expiry=clear_expiry,
        )
        if transcript is not None:
            transcript.side_effect(
                "memory_update", id=entry.id, memory_kind=entry.kind, scope=entry.scope,
                topic=entry.topic, expires_at=_fmt_iso(entry.expires_at),
            )
        return entry.as_dict()

    async def memory_delete(id: int) -> Any:
        _require_trusted()
        deleted = await store.delete(id, allowed_scopes=allowed_scopes)
        if not deleted:
            return {"deleted": False, "error": f"No active memory #{id}"}
        if transcript is not None:
            transcript.side_effect("memory_delete", id=id)
        return {"deleted": True, "id": id}

    string = {"type": "string"}
    kind_prop = {"type": "string", "enum": list(MEMORY_KINDS)}
    scope_prop = {"type": "string", "enum": ["channel", "global"]}
    return [
        Tool(
            "memory_save",
            "Save a new stream/community memory (never for game-code KB facts). "
            "Use kind='always' for standing instructions/persona/tone/active announcements, "
            "or kind='recall' for topic-specific facts/bugs/lore. "
            "Use scope='channel' (default) for this channel only, or scope='global' for memories "
            "shared across every channel. "
            "Set expires_at (ISO-8601 UTC) or expires_in_minutes for temporary info.",
            {
                "type": "object",
                "properties": {
                    "topic": string,
                    "content": string,
                    "kind": kind_prop,
                    "scope": scope_prop,
                    "expires_at": string,
                    "expires_in_minutes": {"type": "number"},
                },
                "required": ["topic", "content", "kind"],
            },
            memory_save,
        ),
        Tool(
            "memory_update",
            "Overwrite or update an existing stream memory by #id (any trusted member may update "
            "channel or global memories, or move one between scope='channel' and scope='global'). "
            "Set clear_expiry=true to remove an expiration time.",
            {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "topic": string,
                    "content": string,
                    "kind": kind_prop,
                    "scope": scope_prop,
                    "expires_at": string,
                    "expires_in_minutes": {"type": "number"},
                    "clear_expiry": {"type": "boolean"},
                },
                "required": ["id"],
            },
            memory_update,
        ),
        Tool(
            "memory_delete",
            "Delete a channel or global stream memory by its numeric #id.",
            {
                "type": "object",
                "properties": {"id": {"type": "integer"}},
                "required": ["id"],
            },
            memory_delete,
        ),
    ]
