"""The site's end of the bot's push channel (see `bot/sitepush.py`).

The listener binds to 127.0.0.1. A connection must send the auth line with the
shared token first; anything else closes it. One bot connection is used at a
time: a newly authenticated one replaces the old. On auth the store forgets
every snapshot (the bot resends all it has, then `synced`), and until `synced`
arrives, or whenever the connection drops, the store is not `live`: the site
then shows the AI job state as unknown rather than stale.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

AUTH_TIMEOUT_S = 5.0
# The bot pings every 15 s; a silent connection is dead.
IDLE_TIMEOUT_S = 60.0
MAX_LINE_BYTES = 1 << 20

Listener = Callable[[str], None]


class PushStore:
    """The latest snapshot per (topic, key), and whether they're current."""

    def __init__(self) -> None:
        self._snapshots: dict[tuple[str, str], Any] = {}
        self.live = False
        self._listeners: list[Listener] = []

    def get(self, topic: str, key: str) -> Any:
        """The payload, or None when there is none or the bot isn't connected."""
        return self._snapshots.get((topic, key)) if self.live else None

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        """Calls `listener(topic)` on every change ("*" when everything changed). Returns the unsubscribe."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def _changed(self, topic: str) -> None:
        for listener in list(self._listeners):
            try:
                listener(topic)
            except Exception:
                logger.exception("Push listener failed")

    def begin_sync(self) -> None:
        self._snapshots.clear()
        if self.live:
            self.live = False
            self._changed("*")

    def synced(self) -> None:
        self.live = True
        self._changed("*")

    def disconnected(self) -> None:
        if self.live:
            self.live = False
            self._changed("*")

    def put(self, topic: str, key: str, payload: Any) -> None:
        if payload is None:
            self._snapshots.pop((topic, key), None)
        else:
            self._snapshots[(topic, key)] = payload
        if self.live:
            self._changed(topic)


class PushListener:
    """Accepts the bot's connection on 127.0.0.1:`port`."""

    def __init__(self, store: PushStore, token: str, port: int, *, host: str = "127.0.0.1",
                 idle_timeout: float = IDLE_TIMEOUT_S):
        self.store = store
        self.token = token
        self.port = port
        self.host = host
        self.idle_timeout = idle_timeout
        self._server: asyncio.base_events.Server | None = None
        self._current: asyncio.StreamWriter | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port, limit=MAX_LINE_BYTES)
        self.port = self._server.sockets[0].getsockname()[1]
        logger.info("Push listener on %s:%s", self.host, self.port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            if self._current is not None:
                self._current.close()
            await self._server.wait_closed()
            self._server = None
        self.store.disconnected()

    def _authorized(self, line: bytes) -> bool:
        if not self.token:
            return False
        try:
            msg = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            return False
        if not isinstance(msg, dict) or msg.get("type") != "auth":
            return False
        return hmac.compare_digest(str(msg.get("token") or "").encode(), self.token.encode())

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        try:
            try:
                first = await asyncio.wait_for(reader.readline(), AUTH_TIMEOUT_S)
            except (asyncio.TimeoutError, ValueError, ConnectionError, OSError):
                return
            if not self._authorized(first):
                logger.warning("Push connection from %s refused: bad auth", peer)
                return
            previous, self._current = self._current, writer
            if previous is not None:
                previous.close()
            self.store.begin_sync()
            logger.info("Bot connected from %s", peer)
            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), self.idle_timeout)
                except (asyncio.TimeoutError, ValueError, ConnectionError, OSError):
                    break
                if not line:
                    break
                if self._current is not writer:
                    return
                self._message(line)
        finally:
            if self._current is writer:
                self._current = None
                self.store.disconnected()
                logger.info("Bot disconnected")
            writer.close()

    def _message(self, line: bytes) -> None:
        try:
            msg = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            logger.warning("Bad push line")
            return
        if not isinstance(msg, dict):
            return
        kind = msg.get("type")
        if kind == "snapshot" and isinstance(msg.get("topic"), str) and isinstance(msg.get("key"), str):
            self.store.put(msg["topic"], msg["key"], msg.get("payload"))
        elif kind == "synced":
            self.store.synced()
