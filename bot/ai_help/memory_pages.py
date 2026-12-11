"""The `!aimemories` pages on the site: `<docs_dir>/memories/<id>.json`.

Each scope (a channel, or the global memories) gets one page with a random
16-hex id, kept in `ids.json`, so `!aimemories` posts the same link every time
(`rf.borkedcube.moe/m/<id>`). The bot rewrites a page's file whenever a memory
changes, and the site (`web/memories.py`) renders the file on each request, so
the page is current when it's loaded; it doesn't update by itself. Memories
that have expired since the file was written are left out when it's shown.

`!aimemories` is for trusted users only, so the random id is the link's secret,
like a conversation's thread id. A page file holds no channel or user id: a
channel's page names it, `ids.json` (never served) maps scopes to page ids.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from bot.ai_help.history_pages import _write_json
from bot.ai_help.memory import GLOBAL_SCOPE, MemoryEntry

logger = logging.getLogger(__name__)

MEMORY_PAGE_ID_RE = re.compile(r"^[0-9a-f]{16}$")
SCHEMA_VERSION = 1
IDS_FILE = "ids.json"


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if dt is not None else None


def entry_json(entry: MemoryEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "kind": entry.kind,
        "global": entry.scope == GLOBAL_SCOPE,
        "topic": entry.topic,
        "content": entry.content,
        "created_by": entry.created_by,
        "updated_by": entry.updated_by,
        "created_at": _iso(entry.created_at),
        "updated_at": _iso(entry.updated_at),
        "expires_at": _iso(entry.expires_at),
    }


@dataclass(frozen=True)
class PageEntry:
    """One memory as its page shows it."""

    id: int
    kind: str
    is_global: bool
    topic: str
    content: str
    created_by: str | None
    updated_by: str | None
    created_at: str | None
    updated_at: str | None
    expires_at: str | None

    @classmethod
    def from_json(cls, data: Any) -> PageEntry | None:
        if not isinstance(data, dict):
            return None
        try:
            return cls(
                id=int(data["id"]), kind=str(data.get("kind") or "recall"), is_global=bool(data.get("global")),
                topic=str(data.get("topic") or ""), content=str(data.get("content") or ""),
                created_by=data.get("created_by") or None, updated_by=data.get("updated_by") or None,
                created_at=data.get("created_at") or None, updated_at=data.get("updated_at") or None,
                expires_at=data.get("expires_at") or None,
            )
        except (KeyError, TypeError, ValueError):
            return None

    def expired(self, now: datetime) -> bool:
        if not self.expires_at:
            return False
        try:
            return datetime.fromisoformat(self.expires_at.replace("Z", "+00:00")) <= now
        except ValueError:
            return False


@dataclass(frozen=True)
class MemoryPage:
    """A scope's memories, as saved for the site.

    Attributes:
        id: The page id.
        channel: The channel's name, or "" for the global page.
        updated_at: When the bot last wrote the file (ISO, UTC).
        entries: The channel's memories and the global ones (only global ones on the global page).
    """

    id: str
    channel: str
    updated_at: str
    entries: tuple[PageEntry, ...] = field(default_factory=tuple)

    @property
    def is_global(self) -> bool:
        return not self.channel


class MemoryPages:
    """The folder of `!aimemories` pages. The bot writes, the site reads.

    Args:
        directory: `<docs_dir>/memories` (created on the first write).
    """

    def __init__(self, directory: str | Path):
        self._root = Path(directory)
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        return self._root

    def path(self, page_id: str) -> Path | None:
        if not isinstance(page_id, str) or not MEMORY_PAGE_ID_RE.match(page_id):
            return None
        return self._root / f"{page_id}.json"

    def _ids(self) -> dict[str, dict[str, str]]:
        try:
            data = json.loads((self._root / IDS_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            str(scope): {"id": str(v["id"]), "name": str(v.get("name") or "")}
            for scope, v in data.items()
            if isinstance(v, dict) and MEMORY_PAGE_ID_RE.match(str(v.get("id") or ""))
        }

    def scopes(self) -> dict[str, str]:
        """Every scope with a page: scope → channel name ("" for global)."""
        return {scope: v["name"] for scope, v in self._ids().items()}

    def page_id(self, scope: str, channel_name: str = "") -> str:
        """The scope's page id, made (and its channel name saved) on first use."""
        with self._lock:
            ids = self._ids()
            known = ids.get(scope)
            name = "" if scope == GLOBAL_SCOPE else channel_name.lstrip("#").lower()
            if known is not None and (known["name"] == name or not name):
                return known["id"]
            page_id = known["id"] if known is not None else secrets.token_hex(8)
            taken = {v["id"] for v in ids.values()}
            while known is None and page_id in taken:
                page_id = secrets.token_hex(8)
            ids[scope] = {"id": page_id, "name": name}
            self._root.mkdir(parents=True, exist_ok=True)
            _write_json(self._root / IDS_FILE, ids)
            return page_id

    def write(self, scope: str, channel_name: str, entries: Iterable[MemoryEntry]) -> str:
        """Saves a scope's page with these memories. Returns its id."""
        page_id = self.page_id(scope, channel_name)
        name = "" if scope == GLOBAL_SCOPE else (self.scopes().get(scope) or channel_name.lstrip("#").lower())
        data = {
            "v": SCHEMA_VERSION, "id": page_id, "channel": name,
            "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "entries": [entry_json(e) for e in entries],
        }
        with self._lock:
            self._root.mkdir(parents=True, exist_ok=True)
            _write_json(self._root / f"{page_id}.json", data)
        return page_id

    def load(self, page_id: str) -> MemoryPage | None:
        path = self.path(page_id)
        if path is None:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("id") != page_id:
            return None
        entries = tuple(e for e in (PageEntry.from_json(x) for x in data.get("entries") or ()) if e is not None)
        return MemoryPage(id=page_id, channel=str(data.get("channel") or ""),
                          updated_at=str(data.get("updated_at") or ""), entries=entries)

    def stamp(self, page_id: str) -> tuple[int, int] | None:
        path = self.path(page_id)
        if path is None:
            return None
        try:
            st = path.stat()
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size
