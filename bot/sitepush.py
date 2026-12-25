"""The bot's one-way push channel to the public site (`python -m web`).

The site runs as its own process on the same computer. The bot connects to the
site's push listener on `127.0.0.1:<SITE_PUSH_PORT>` and sends JSON lines:

- `{"type": "auth", "token": ..., "v": 1}` first,
- then every snapshot it holds, and `{"type": "synced"}` once they're all sent,
- then `{"type": "snapshot", "topic", "key", "payload", "at"}` as they change
  (`payload` null removes the key), and `{"type": "ping"}` when idle.

A snapshot is the whole current state for one (topic, key), so the site keeps the
latest one per key and nothing is lost by coalescing or by a reconnect: after
reconnecting the bot resends the latest snapshot of every key.

The site sends lines back too. Protocol 2: `{"type": "demand", "topic",
"keys"}`, the keys of a topic someone is watching, whenever they change and
after each connect. The bot produces those keys only while they're demanded
(`demand()`), and forgets all demand when the connection drops. A site that
speaks protocol 1 never sends demand. `add_demand_listener()` hears each change
on the main loop, whichever publisher is the process's at the time.

Protocol 4: `{"type": "lookup", "id", "login", "k"}`, a `/items` viewer asking
for a Twitch user's characters (`k` is the signed key of a `!stock all`
link, or absent). The bot answers `{"type": "lookup.reply", "id", "payload"}`
with what `set_lookup_handler()`'s handler returns (see `bot/viewerlookup.py`).
Replies are not kept: one the connection drops before sending is lost, and the
site gives up waiting for it.

Protocol 5: events from outside that the site received for the bot (Kick's
webhooks, `web/kick.py`). The bot sends `{"type": "events", "on": true}` once
something handles them (`set_event_handler()`), and after each connect. Then
the site sends `{"type": "event", "source", "id", "kind", "version", "at",
"payload"}` lines, and the bot answers `{"type": "event.ack", "id"}` once one
is handled. What wasn't acknowledged is sent again to the next connection, so
the handler must know an event it has seen.

`publish()` never blocks and is safe from any thread or event loop (twitchAPI
runs commands on its own loops). It serializes the payload right away, coalesces
with an update to the same key that hasn't gone out yet, and drops the update
when `max_pending` other keys are already waiting. The sender is one task on the
main loop. When the site is down it retries with backoff and nothing else
happens.

Topics:

- `ai.jobs` (key `all`): the open `!ask` turns and the queued and running
  research and audit jobs. See `AiHelpService.live_payload()`.
- `players` (key: town name): a town's players for `/p/<town>`, every 10 s
  while demanded. `players.towns` (key `all`): the towns the bot runs,
  and (key `platforms`) where each one streams, `{town: ["twitch", "kick"]}`.
  `players.history` (key `<town>@<seconds>`): a town's graphs over a longer
  range, every 1 to 5 minutes while demanded. See `bot/playerfeed.py`.
- `stock` (key: town name): a town's stock counts and coins for `/items`, every
  45 s while the site demands the key `all`. See `bot/stockfeed.py`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import threading
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 5
DEFAULT_MAX_PENDING = 256
DEFAULT_MAX_KEYS = 1024
PING_INTERVAL_S = 15.0
# The largest snapshot line sent; larger ones are dropped. The site reads lines
# up to web.push.MAX_LINE_BYTES, and a line over that would break the
# connection on every reconnect, since the latest snapshots are resent.
MAX_SNAPSHOT_BYTES = 8 << 20
CONNECT_TIMEOUT_S = 5.0
WRITE_TIMEOUT_S = 10.0
MIN_BACKOFF_S = 1.0
MAX_BACKOFF_S = 30.0
# The longest line read from the site; web/kick.py keeps its events well under it
MAX_SITE_LINE_BYTES = 1 << 20

Key = tuple[str, str]
DemandListener = Callable[[str, frozenset[str]], None]
MAX_DEMAND_KEYS = 256
# Answers a lookup: (login, signed key or None) -> the reply's payload.
LookupHandler = Callable[[str, "str | None"], Awaitable[dict[str, Any]]]
# Handles an event line. True when it's done with it, False to get it again after a reconnect.
EventHandler = Callable[[dict[str, Any]], Awaitable[bool]]
# Lookups answered at once; more get a busy reply.
MAX_LOOKUPS = 8
LOOKUP_ID_MAX = 32


class SitePublisher:
    """Sends snapshots to the site, reconnecting as needed.

    Args:
        host: The site's push listener host (127.0.0.1).
        port: Its port.
        token: The shared token the listener checks.
        max_pending: Keys that may wait to be sent; more are dropped.
        max_keys: Keys whose latest snapshot is kept for resending.
    """

    def __init__(
        self,
        host: str,
        port: int,
        token: str,
        *,
        max_pending: int = DEFAULT_MAX_PENDING,
        max_keys: int = DEFAULT_MAX_KEYS,
        ping_interval: float = PING_INTERVAL_S,
        min_backoff: float = MIN_BACKOFF_S,
        max_backoff: float = MAX_BACKOFF_S,
    ):
        self.host = host
        self.port = port
        self.token = token
        self.max_pending = max_pending
        self.max_keys = max_keys
        self.ping_interval = ping_interval
        self.min_backoff = min_backoff
        self.max_backoff = max_backoff
        self._lock = threading.Lock()
        self._pending: OrderedDict[Key, str] = OrderedDict()
        self._latest: dict[Key, str] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self.dropped = 0
        self.connected = False
        self._lost_at: float | None = None  # when the last connection ended
        self.connections = 0
        # topic -> the keys the site wants now (main loop only)
        self._demand: dict[str, frozenset[str]] = {}
        self._demand_listeners: list[DemandListener] = []
        self.lookup_handler: LookupHandler | None = None
        self._replies: list[str] = []
        self._lookups: set[asyncio.Task[None]] = set()
        self.event_handler: EventHandler | None = None
        self._events: set[asyncio.Task[None]] = set()
        # Lines about events. Not limited like the replies: the site limits the events
        self._event_lines: list[str] = []

    # Any thread

    def connected_within(self, seconds: float) -> bool:
        """Whether the site is connected, or was at most so long ago. From any thread."""
        if self.connected:
            return True
        lost = self._lost_at
        return lost is not None and time.monotonic() - lost <= seconds

    def publish(self, topic: str, key: str, payload: Any) -> bool:
        """Queues the latest `payload` for (topic, key); None removes the key. Returns False if dropped."""
        k = (str(topic), str(key))
        try:
            line = json.dumps(
                {"type": "snapshot", "topic": k[0], "key": k[1], "payload": payload, "at": time.time()},
                ensure_ascii=False, default=str, separators=(",", ":"),
            )
        except (TypeError, ValueError):
            logger.warning("Couldn't serialize a %s snapshot", topic, exc_info=True)
            return False
        size = len(line.encode("utf-8"))
        if size > MAX_SNAPSHOT_BYTES:
            logger.warning("Dropped a %s snapshot for %s: %d bytes is over %d", k[0], k[1], size, MAX_SNAPSHOT_BYTES)
            with self._lock:
                self.dropped += 1
            return False
        with self._lock:
            if payload is None:
                self._latest.pop(k, None)
            elif k in self._latest or len(self._latest) < self.max_keys:
                self._latest[k] = line
            if k in self._pending:
                self._pending[k] = line
            elif len(self._pending) >= self.max_pending:
                self.dropped += 1
                return False
            else:
                self._pending[k] = line
        self._signal()
        return True

    def latest(self, topic: str, key: str) -> Any:
        """The payload last published for (topic, key), or None (for tests and status)."""
        with self._lock:
            line = self._latest.get((topic, key))
        return json.loads(line)["payload"] if line is not None else None

    def demand(self, topic: str) -> frozenset[str]:
        """The keys of `topic` the site's viewers are watching; empty while disconnected."""
        return self._demand.get(topic, frozenset())

    def add_demand_listener(self, listener: DemandListener) -> Callable[[], None]:
        """Calls `listener(topic, keys)` on the main loop when a topic's demand changes. Returns the removal."""
        self._demand_listeners.append(listener)
        return lambda: self._demand_listeners.remove(listener) if listener in self._demand_listeners else None

    def _set_demand(self, topic: str, keys: frozenset[str]) -> None:
        if self._demand.get(topic, frozenset()) == keys:
            return
        if keys:
            self._demand[topic] = keys
        else:
            self._demand.pop(topic, None)
        listeners = list(self._demand_listeners)
        if self is _publisher:
            listeners += [x for x in _demand_listeners if x not in listeners]
        for listener in listeners:
            try:
                listener(topic, keys)
            except Exception:
                logger.exception("Demand listener failed")

    def _clear_demand(self) -> None:
        for topic in list(self._demand):
            self._set_demand(topic, frozenset())

    def _receive(self, line: bytes) -> None:
        """One line from the site."""
        try:
            msg = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            logger.warning("Site push: bad line from the site")
            return
        if not isinstance(msg, dict):
            return
        if msg.get("type") == "lookup":
            self._lookup(msg)
            return
        if msg.get("type") == "event":
            self._event(msg)
            return
        if msg.get("type") != "demand":
            return
        topic, keys = msg.get("topic"), msg.get("keys")
        if not isinstance(topic, str) or not isinstance(keys, list):
            return
        self._set_demand(topic, frozenset(k for k in keys[:MAX_DEMAND_KEYS] if isinstance(k, str)))

    def _lookup(self, msg: dict[str, Any]) -> None:
        """Starts answering a lookup line (main loop)."""
        req_id, login, key = msg.get("id"), msg.get("login"), msg.get("k")
        if not isinstance(req_id, (str, int)) or len(str(req_id)) > LOOKUP_ID_MAX or not isinstance(login, str):
            return
        key = key if isinstance(key, str) else None
        handler = self.lookup_handler or (_lookup_handler if self is _publisher else None)
        if handler is None:
            self._reply(req_id, {"login": login, "error": "The bot can't look up characters."})
            return
        if len(self._lookups) >= MAX_LOOKUPS:
            self._reply(req_id, {"login": login, "error": "Too many lookups at once; try again in a moment."})
            return
        task = asyncio.create_task(self._answer(handler, req_id, login, key), name="site-lookup")
        self._lookups.add(task)
        task.add_done_callback(self._lookups.discard)

    async def _answer(self, handler: LookupHandler, req_id: str | int, login: str, key: str | None) -> None:
        try:
            payload = await handler(login, key)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Site lookup failed")
            payload = {"login": login, "error": "The lookup failed."}
        self._reply(req_id, payload)

    def _current_event_handler(self) -> EventHandler | None:
        return self.event_handler or (_event_handler if self is _publisher else None)

    def _event(self, msg: dict[str, Any]) -> None:
        """Starts handling an event line (main loop). Handlers start in the order of the lines."""
        handler = self._current_event_handler()
        if handler is None or not isinstance(msg.get("id"), str):
            return  # not acknowledged, so the site keeps it
        task = asyncio.create_task(self._handle_event(handler, msg), name="site-event")
        self._events.add(task)
        task.add_done_callback(self._events.discard)

    async def _handle_event(self, handler: EventHandler, msg: dict[str, Any]) -> None:
        try:
            done = await handler(msg)
        except Exception:
            logger.exception("Handling an event from the site failed")
            return
        if done:
            self._event_lines.append(json.dumps({"type": "event.ack", "id": msg["id"]}))
            self._signal()

    def event_handler_changed(self) -> None:
        """Tells the site whether to send events (main loop). A new connection is told by itself."""
        if self.connected:
            self._event_lines.append(self._events_line())
            self._signal()

    def _events_line(self) -> str:
        return json.dumps({"type": "events", "on": self._current_event_handler() is not None})

    def _reply(self, req_id: str | int, payload: dict[str, Any]) -> None:
        try:
            line = json.dumps({"type": "lookup.reply", "id": req_id, "payload": payload},
                              ensure_ascii=False, default=str, separators=(",", ":"))
        except (TypeError, ValueError):
            logger.warning("Couldn't serialize a lookup reply", exc_info=True)
            return
        with self._lock:
            if len(self._replies) >= self.max_pending:
                self.dropped += 1
                return
            self._replies.append(line)
        self._signal()

    async def _read(self, reader: asyncio.StreamReader) -> None:
        """Reads the site's lines until it closes the connection."""
        while True:
            line = await reader.readline()
            if not line:
                return
            self._receive(line)

    def _signal(self) -> None:
        loop, wake = self._loop, self._wake
        if loop is None or wake is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            wake.set()
            return
        try:
            loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass  # The loop closed meanwhile

    def _take_pending(self) -> list[str]:
        with self._lock:
            lines = list(self._pending.values()) + self._replies + self._event_lines
            self._pending.clear()
            self._replies = []
            self._event_lines = []
        return lines

    def _take_resync(self) -> list[str]:
        """Every latest snapshot, for a new connection; what was pending goes out with it.

        Lookup replies meant for the last connection are dropped: that site gave up on them. So are
        event acknowledgements: the site sends those events again.
        """
        with self._lock:
            self._pending.clear()
            self._replies = []
            self._event_lines = []
            return list(self._latest.values())

    # Main loop

    def start(self) -> None:
        """Starts the sender on the running loop."""
        if self._task is not None and not self._task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="site-push")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for lookup in [*self._lookups, *self._events]:
            lookup.cancel()
        self.connected = False
        self._clear_demand()

    async def _run(self) -> None:
        backoff = self.min_backoff
        while True:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port, limit=MAX_SITE_LINE_BYTES), CONNECT_TIMEOUT_S,
                )
            except (OSError, asyncio.TimeoutError) as e:
                logger.debug("Site push: can't connect to %s:%s (%r)", self.host, self.port, e)
            else:
                before = self.connections
                try:
                    await self._serve(reader, writer)
                except (OSError, asyncio.TimeoutError, ConnectionError) as e:
                    logger.info("Site push connection lost: %r", e)
                finally:
                    if self.connected:
                        self._lost_at = time.monotonic()
                    self.connected = False
                    self._clear_demand()
                    if self.connections > before:
                        backoff = self.min_backoff
                    writer.close()
                    try:
                        await asyncio.wait_for(writer.wait_closed(), 2)
                    except (OSError, asyncio.TimeoutError, ConnectionError):
                        pass
            await asyncio.sleep(backoff * random.uniform(0.8, 1.2))
            backoff = min(backoff * 2, self.max_backoff)

    async def _send(self, writer: asyncio.StreamWriter, lines: list[str]) -> None:
        if not lines:
            return
        writer.write(("\n".join(lines) + "\n").encode("utf-8"))
        await asyncio.wait_for(writer.drain(), WRITE_TIMEOUT_S)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Runs one connection until it fails."""
        assert self._wake is not None
        auth = json.dumps({"type": "auth", "token": self.token, "v": PROTOCOL_VERSION})
        await self._send(writer, [auth, *self._take_resync(), json.dumps({"type": "synced"})])
        self.connected = True
        self.event_handler_changed()
        self.connections += 1
        logger.info("Site push connected to %s:%s", self.host, self.port)
        # The site sends demand, lookup and event lines; a read that ends means it closed the connection.
        closed = asyncio.create_task(self._read(reader))
        try:
            while True:
                waiter = asyncio.create_task(self._wake.wait())
                done, _ = await asyncio.wait({waiter, closed}, timeout=self.ping_interval,
                                             return_when=asyncio.FIRST_COMPLETED)
                if waiter not in done:
                    waiter.cancel()
                if closed in done:
                    raise ConnectionError("the site closed the connection")
                self._wake.clear()
                lines = self._take_pending()
                await self._send(writer, lines or [json.dumps({"type": "ping"})])
        finally:
            closed.cancel()
            if closed.done() and not closed.cancelled() and closed.exception() is not None:
                logger.info("Site push: reading from the site failed: %r", closed.exception())


_publisher: SitePublisher | None = None
# Listeners of the process's publisher, whichever it is (`add_demand_listener`).
_demand_listeners: list[DemandListener] = []
# What answers the process's publisher's lookups (`set_lookup_handler`).
_lookup_handler: LookupHandler | None = None
# What handles the process's publisher's events (`set_event_handler`).
_event_handler: EventHandler | None = None


def publisher() -> SitePublisher | None:
    """The process's publisher, or None when the site is off."""
    return _publisher


def enabled() -> bool:
    return _publisher is not None


def publish(topic: str, key: str, payload: Any) -> bool:
    """Publishes through the process's publisher; does nothing (False) when the site is off."""
    pub = _publisher
    return pub.publish(topic, key, payload) if pub is not None else False


def demand(topic: str) -> frozenset[str]:
    """The keys of `topic` the site wants now; empty when the site is off or disconnected."""
    pub = _publisher
    return pub.demand(topic) if pub is not None else frozenset()


def add_demand_listener(listener: DemandListener) -> Callable[[], None]:
    """Calls `listener(topic, keys)` on the main loop whenever the site's demand for a topic changes.

    It hears the process's publisher, also one started or replaced after this
    call, so it can be added before the site starts or when it is off.

    Args:
        listener: Called with the topic and its keys now (empty when no one
            watches, or the site disconnected).

    Returns:
        A function that removes the listener.
    """
    _demand_listeners.append(listener)

    def remove() -> None:
        if listener in _demand_listeners:
            _demand_listeners.remove(listener)

    return remove


def set_lookup_handler(handler: LookupHandler | None) -> None:
    """Answers the site's lookups with `handler(login, key)`, whichever publisher is the process's.

    Without one, every lookup gets an error reply.
    """
    global _lookup_handler
    _lookup_handler = handler


def set_event_handler(handler: EventHandler | None) -> None:
    """Handles the events the site passes on with `handler(line)`, whichever publisher is the process's.

    Call it on the main loop, where the handler also runs. Without one the site keeps the events a while.
    """
    global _event_handler
    _event_handler = handler
    if _publisher is not None:
        _publisher.event_handler_changed()


def start_publisher(settings: Any) -> SitePublisher | None:
    """Starts the publisher on the running loop if the site is configured (`SITE_PUBLIC_URL` and the token)."""
    global _publisher
    if not getattr(settings, "site_public_url", ""):
        return None
    if not settings.site_push_token:
        logger.warning("SITE_PUBLIC_URL is set but SITE_PUSH_TOKEN isn't: the live site gets no updates")
        return None
    if _publisher is None:
        _publisher = SitePublisher("127.0.0.1", settings.site_push_port, settings.site_push_token)
    _publisher.start()
    return _publisher


async def stop_publisher() -> None:
    global _publisher
    pub = _publisher
    if pub is not None:
        await pub.stop()  # Still the process's: its listeners hear the demand cleared.
    if _publisher is pub:
        _publisher = None


def set_publisher(pub: SitePublisher | None) -> None:
    """Replaces the process's publisher (tests)."""
    global _publisher
    _publisher = pub
