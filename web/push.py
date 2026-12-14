"""The site's end of the bot's push channel (see `bot/sitepush.py`).

The listener binds to 127.0.0.1. A connection must send the auth line with the
shared token first; anything else closes it. One bot connection is used at a
time: a newly authenticated one replaces the old. On auth the store forgets
every snapshot (the bot resends all it has, then `synced`), and until `synced`
arrives, or whenever the connection drops, the store is not `live`: the site
then shows the AI job state as unknown rather than stale.

The site also tells the bot which keys of a topic its viewers are watching
(`set_demand`), with a `demand` line sent on every change and again to each new
connection. Only a bot that said protocol 2 or later in its auth line gets
them: protocol 1 bots take any line from the site as the connection closing.

`lookup()` asks the bot for a Twitch user's characters for `/items` (a
`lookup` line, answered by a `lookup.reply` line with the same id). Only a bot
on protocol 4 or later gets them; older ones ignore lines they don't know, but
would never answer.
"""

from __future__ import annotations

import asyncio
import hmac
import itertools
import json
import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

AUTH_TIMEOUT_S = 5.0
# The first protocol whose bot reads demand lines.
DEMAND_PROTOCOL = 2
# The first protocol whose bot answers lookup lines.
LOOKUP_PROTOCOL = 4
# How long a lookup waits for the bot's reply.
LOOKUP_TIMEOUT_S = 20.0
# Lookups waiting at once; more are refused.
MAX_PENDING_LOOKUPS = 64
# The bot pings every 15 s; a silent connection is dead.
IDLE_TIMEOUT_S = 60.0
# Only the bot on this machine can connect. Its snapshots stay under
# bot.sitepush.MAX_SNAPSHOT_BYTES, half of this.
MAX_LINE_BYTES = 16 << 20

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

    def keys(self, topic: str) -> list[str]:
        """The keys `topic` has snapshots for (none while the bot isn't connected)."""
        return sorted(k for t, k in self._snapshots if t == topic) if self.live else []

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
        self._line_limit = MAX_LINE_BYTES
        self._current: asyncio.StreamWriter | None = None
        self._current_version = 0
        self._demand: dict[str, list[str]] = {}
        self._lookup_ids = itertools.count(1)
        # lookup id -> the future its reply resolves
        self._lookups: dict[str, asyncio.Future[dict[str, Any] | None]] = {}

    @property
    def can_look_up(self) -> bool:
        """Whether a bot that answers lookups is connected."""
        writer = self._current
        return writer is not None and self._current_version >= LOOKUP_PROTOCOL and not writer.is_closing()

    async def lookup(self, login: str, key: str | None = None, *,
                     timeout: float = LOOKUP_TIMEOUT_S) -> dict[str, Any] | None:
        """Asks the bot for `login`'s characters (`bot/viewerlookup.py`).

        Args:
            login: The Twitch login.
            key: The signed key from a `!stock all site` link, which adds the user's credits.
            timeout: How long to wait for the reply.

        Returns:
            The bot's reply, or None when no bot that answers lookups is
            connected, too many lookups are waiting, or the reply doesn't come in time.
        """
        writer = self._current
        if not self.can_look_up or writer is None or len(self._lookups) >= MAX_PENDING_LOOKUPS:
            return None
        req_id = str(next(self._lookup_ids))
        msg: dict[str, Any] = {"type": "lookup", "id": req_id, "login": login}
        if key:
            msg["k"] = key
        future: asyncio.Future[dict[str, Any] | None] = asyncio.get_running_loop().create_future()
        self._lookups[req_id] = future
        try:
            writer.write((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))
            return await asyncio.wait_for(future, timeout)
        except (ConnectionError, OSError, RuntimeError, asyncio.TimeoutError):
            return None
        finally:
            self._lookups.pop(req_id, None)

    def _end_lookups(self) -> None:
        """The bot is gone: its replies won't come."""
        for future in self._lookups.values():
            if not future.done():
                future.set_result(None)

    def set_demand(self, topic: str, keys: set[str] | frozenset[str]) -> None:
        """The keys of `topic` someone is watching now; sent to the bot when they change."""
        wanted = sorted(keys)
        if self._demand.get(topic, []) == wanted:
            return
        if wanted:
            self._demand[topic] = wanted
        else:
            self._demand.pop(topic, None)
        self._send_demand(topic, wanted)

    def demand(self, topic: str) -> list[str]:
        return list(self._demand.get(topic, []))

    def _send_demand(self, topic: str, keys: list[str], writer: asyncio.StreamWriter | None = None) -> None:
        writer = writer or self._current
        if writer is None or self._current_version < DEMAND_PROTOCOL or writer.is_closing():
            return
        line = json.dumps({"type": "demand", "topic": topic, "keys": keys}, separators=(",", ":")) + "\n"
        try:
            writer.write(line.encode("utf-8"))
        except (ConnectionError, OSError, RuntimeError):
            logger.debug("Couldn't send demand", exc_info=True)

    async def start(self) -> None:
        self._line_limit = MAX_LINE_BYTES
        self._server = await asyncio.start_server(self._handle, self.host, self.port, limit=self._line_limit)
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

    def _authorized(self, line: bytes) -> int:
        """The bot's protocol version if the auth line is good, else 0."""
        if not self.token:
            return 0
        try:
            msg = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            return 0
        if not isinstance(msg, dict) or msg.get("type") != "auth":
            return 0
        if not hmac.compare_digest(str(msg.get("token") or "").encode(), self.token.encode()):
            return 0
        try:
            return max(1, int(msg.get("v") or 1))
        except (TypeError, ValueError):
            return 1

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        try:
            try:
                first = await asyncio.wait_for(reader.readline(), AUTH_TIMEOUT_S)
            except (asyncio.TimeoutError, ValueError, ConnectionError, OSError):
                return
            version = self._authorized(first)
            if not version:
                logger.warning("Push connection from %s refused: bad auth", peer)
                return
            previous, self._current = self._current, writer
            self._current_version = version
            if previous is not None:
                self._end_lookups()
                previous.close()
            self.store.begin_sync()
            logger.info("Bot connected from %s (protocol %s)", peer, version)
            for topic, keys in self._demand.items():
                self._send_demand(topic, keys, writer)
            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), self.idle_timeout)
                except ValueError:
                    # readline's overrun: the bot would resend it on every reconnect
                    logger.warning("Bot sent a line over %d bytes; dropping the connection", self._line_limit)
                    break
                except (asyncio.TimeoutError, ConnectionError, OSError):
                    break
                if not line:
                    break
                if self._current is not writer:
                    return
                self._message(line)
        finally:
            if self._current is writer:
                self._current = None
                self._end_lookups()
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
        elif kind == "lookup.reply":
            future = self._lookups.get(str(msg.get("id")))
            payload = msg.get("payload")
            if future is not None and not future.done() and isinstance(payload, dict):
                future.set_result(payload)
