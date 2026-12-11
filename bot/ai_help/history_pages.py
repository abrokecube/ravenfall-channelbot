"""The `!aisessions` pages on the site: saved filters, `<docs_dir>/history/<id>.json`.

`!aisessions` saves whose conversations to show (one user, or everyone), from
when, and an optional search, under a random 16-hex id, and posts
`rf.borkedcube.moe/h/<id>`. The site (`web/history.py`) reads the filter and
builds the page from the transcripts on disk, following new conversations for
`LIVE_S` after the command; then the page stays as it was at that point. A
filter file is kept for `KEEP_S` (transcripts older than that are gone anyway).

The site never serves a filter file. It holds the Twitch user id and login of
whose conversations to show, which the page shows anyway (as the owner's name).
Asking again for the same filter within `REUSE_S` gives the same link.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

HISTORY_ID_RE = re.compile(r"^[0-9a-f]{16}$")
SCHEMA_VERSION = 1
LIVE_S = 86400.0
KEEP_S = 7 * 86400.0
REUSE_S = 3600.0
MAX_SEARCH_CHARS = 100


@dataclass(frozen=True)
class HistoryQuery:
    """One `!aisessions` page's filter.

    Attributes:
        id: The page id (`HISTORY_ID_RE`).
        user_id: Whose conversations, by Twitch user id (None: by login, or everyone).
        login: Whose conversations, by login (None with no `user_id`: everyone).
        start: Epoch seconds: conversations with a line from here on.
        search: Only conversations with a line containing this ("" for all).
        created: When the command ran (epoch seconds).
    """

    id: str
    user_id: str | None
    login: str | None
    start: float
    search: str
    created: float

    @property
    def everyone(self) -> bool:
        return self.user_id is None and self.login is None

    @property
    def live_until(self) -> float:
        """When the page stops following new conversations."""
        return self.created + LIVE_S

    def to_json(self) -> dict[str, Any]:
        return {"v": SCHEMA_VERSION, "id": self.id, "user_id": self.user_id, "login": self.login,
                "start": self.start, "search": self.search, "created": self.created}

    @classmethod
    def from_json(cls, data: Any) -> HistoryQuery | None:
        if not isinstance(data, dict) or not HISTORY_ID_RE.match(str(data.get("id") or "")):
            return None
        try:
            return cls(
                id=str(data["id"]),
                user_id=str(data["user_id"]) if data.get("user_id") else None,
                login=str(data["login"]).lower() if data.get("login") else None,
                start=float(data["start"]),
                search=str(data.get("search") or "")[:MAX_SEARCH_CHARS],
                created=float(data["created"]),
            )
        except (KeyError, TypeError, ValueError):
            return None


class HistoryStore:
    """The folder of saved `!aisessions` filters. Shared by the bot (writes) and the site (reads).

    Args:
        directory: `<docs_dir>/history` (created on the first save).
        now: Wall-clock seconds, replaceable in tests.
    """

    def __init__(self, directory: str | Path, *, now=time.time):
        self._root = Path(directory)
        self._now = now
        self._lock = threading.Lock()

    def path(self, page_id: str) -> Path | None:
        if not isinstance(page_id, str) or not HISTORY_ID_RE.match(page_id):
            return None
        return self._root / f"{page_id}.json"

    def _all(self) -> list[HistoryQuery]:
        try:
            files = list(self._root.glob("*.json"))
        except OSError:
            return []
        out = []
        for f in files:
            q = self.load(f.stem)
            if q is not None:
                out.append(q)
        return out

    def save(self, *, user_id: str | None, login: str | None, start: float, search: str = "") -> HistoryQuery:
        """Save a filter, or return the same caller's matching one from the last `REUSE_S`.

        An earlier filter is reused when it has the same user and search, started
        no later than `start`, and is still within `REUSE_S` of being made.
        """
        now = self._now()
        login = login.lower() if login else None
        search = " ".join(str(search or "").split())[:MAX_SEARCH_CHARS]
        with self._lock:
            for q in self._all():
                if (q.user_id, q.login, q.search) == (user_id, login, search) and q.start <= start \
                        and now - q.created < REUSE_S:
                    return q
            self._root.mkdir(parents=True, exist_ok=True)
            page_id = secrets.token_hex(8)
            while (self._root / f"{page_id}.json").exists():
                page_id = secrets.token_hex(8)
            query = HistoryQuery(id=page_id, user_id=user_id, login=login, start=start, search=search, created=now)
            _write_json(self._root / f"{page_id}.json", query.to_json())
        return query

    def load(self, page_id: str) -> HistoryQuery | None:
        """The filter with this id, or None if it's invalid, missing or older than `KEEP_S`."""
        path = self.path(page_id)
        if path is None:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        query = HistoryQuery.from_json(data)
        if query is None or query.id != page_id or self._now() - query.created > KEEP_S:
            return None
        return query

    def cleanup(self) -> int:
        """Delete filters older than `KEEP_S` (by when they were made, like `load`), and
        unreadable files and leftover temporary files by their age. Returns how many went."""
        removed = 0
        cutoff = self._now() - KEEP_S
        try:
            files = list(self._root.glob("*.json")) + list(self._root.glob(".*.tmp"))
        except OSError:
            return 0
        for f in files:
            try:
                made = None
                if f.suffix == ".json":
                    try:
                        query = HistoryQuery.from_json(json.loads(f.read_text(encoding="utf-8")))
                    except ValueError:
                        query = None
                    made = query.created if query is not None else None
                if (made if made is not None else f.stat().st_mtime) < cutoff:
                    f.unlink()
                    removed += 1
            except OSError:
                continue
        return removed


def _write_json(path: Path, data: Any) -> None:
    """Writes JSON atomically (a temporary file, then a replace, retried while the site has it open)."""
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    fd, tmp = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            __ = f.write(text)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
