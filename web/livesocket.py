"""The site's live updates over WebSockets: `/s/<thread_id>/events`,
`/h/<id>/events` and `/p/<town>/events`.

Every message is one JSON text frame, `{"type": <event>, "data": {...}}`. The
server sends `{"type": "ping"}` every `PING_INTERVAL_S` and the page answers
`{"type": "pong"}`; a viewer that sends nothing for `PONG_TIMEOUT_S` is closed,
which frees its connection slot and its demand. Behind `cloudflared` a closed
tab doesn't always close the connection to the site, so without this reply the
site would keep writing into the tunnel forever. Pings are text frames, not
protocol pings, so they go end to end through Cloudflare (resetting its idle
timeout too), and the server sends them because a background tab's timers are
throttled.

A message going to many viewers is encoded once (`encode`) and queued as
that text: `LiveSocket.pump` sends a queued string as it is.

Close codes the pages (`static/socket.js`) act on: `RESYNC` reconnects at once
(the viewer fell behind and starts again from a whole state), 4000 plus an HTTP
status refuses the connection for good (4404 gone, 4429 too many connections),
and `TIMED_OUT` is a viewer that stopped answering.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

logger = logging.getLogger(__name__)

PING_INTERVAL_S = 25.0
PONG_TIMEOUT_S = 60.0
# Viewers only send `pong` and `range`.
MAX_CLIENT_MESSAGE = 1024
# How long a close waits for the viewer's close frame: one that stopped answering won't send it.
CLOSE_TIMEOUT_S = 2.0
RESYNC = 4000
TIMED_OUT = 4408
REFUSED_BASE = 4000

Event = tuple[str, dict[str, Any]]
# What a viewer's queue holds: an event, or one already encoded (`encode`).
Outgoing = Event | str
MessageHandler = Callable[[dict[str, Any]], Awaitable[None]]


def encode(event: str, data: dict[str, Any] | None = None) -> str:
    """One message as the text frame `LiveSocket` sends.

    Args:
        event: The message's type.
        data: Its data, if any.

    Returns:
        The JSON text.
    """
    message: dict[str, Any] = {"type": event}
    if data is not None:
        message["data"] = data
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


def wants_websocket(request: web.Request) -> bool:
    """Whether the request asks to upgrade to a WebSocket."""
    return "websocket" in request.headers.get("Upgrade", "").lower()


def origin_allowed(request: web.Request, site_host: str) -> bool:
    """Whether a WebSocket upgrade comes from the site's own pages.

    A browser always sends `Origin` on a WebSocket upgrade, so another site's
    page can't open one to this site from its viewer's browser. A request
    without `Origin` isn't from a browser page and is let through.

    Args:
        request: The upgrade request.
        site_host: The public host (`SITE_PUBLIC_URL`'s), or empty.

    Returns:
        True if `Origin` is missing or names the public host or the request's own host.
    """
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    try:
        host = urlsplit(origin.strip()).netloc.lower()
    except ValueError:
        return False
    if not host:
        return False
    allowed = {request.host.lower()}
    if site_host:
        allowed.add(site_host)
    return host in allowed


def new_socket(close_timeout: float = CLOSE_TIMEOUT_S) -> web.WebSocketResponse:
    """A response for one viewer: small inbound messages, and no protocol heartbeat (ours is in the messages).

    Args:
        close_timeout: How long closing waits for the viewer's close frame.
    """
    return web.WebSocketResponse(max_msg_size=MAX_CLIENT_MESSAGE, timeout=close_timeout)


async def refuse(request: web.Request, status: int, text: str,
                 headers: dict[str, str] | None = None) -> web.StreamResponse:
    """Turns a request away.

    An upgrade is accepted and closed at once with `REFUSED_BASE + status`, since
    a browser's `WebSocket` can't see a refused handshake's status; the page
    then shows why and stops reconnecting. A plain request gets the status.

    Args:
        request: The request.
        status: The HTTP status (404, 429).
        text: Why, short (it goes in the close frame).
        headers: Extra headers for a plain response.

    Returns:
        The response.
    """
    if not wants_websocket(request):
        return web.Response(status=status, text=text, headers=headers)
    ws = new_socket()
    if not ws.can_prepare(request).ok:
        return web.Response(status=status, text=text, headers=headers)
    __ = await ws.prepare(request)
    __ = await ws.close(code=REFUSED_BASE + status, message=text.encode("utf-8")[:120])
    return ws


class LiveSocket:
    """One viewer's open socket: events out, the viewer's messages in, and the keepalive.

    Args:
        ws: The prepared socket.
        ping_s: How often to ping the viewer.
        timeout_s: How long the viewer may stay silent before it's closed.
    """

    def __init__(self, ws: web.WebSocketResponse, *, ping_s: float = PING_INTERVAL_S,
                 timeout_s: float = PONG_TIMEOUT_S):
        self.ws = ws
        self.ping_s = ping_s
        self.timeout_s = timeout_s
        self.last_seen = time.monotonic()
        self.timed_out = False
        # The reader can send too (a range's history): one frame at a time.
        self._lock = asyncio.Lock()

    async def send(self, event: str, data: dict[str, Any] | None = None) -> None:
        """Sends one message. Raises ConnectionError once the viewer is gone."""
        await self.send_text(encode(event, data))

    async def send_text(self, text: str) -> None:
        """Sends one message already encoded with `encode` (the same text can go to
        every viewer). Raises ConnectionError once the viewer is gone."""
        async with self._lock:
            if self.ws.closed:
                raise ConnectionResetError("The socket is closed")
            try:
                # A viewer that stops reading mustn't hold the socket past its timeout.
                await asyncio.wait_for(self.ws.send_str(text), self.timeout_s)
            except (RuntimeError, asyncio.TimeoutError) as e:
                raise ConnectionResetError(str(e) or "Send timed out") from e

    async def close(self, code: int = 1000, message: str = "") -> None:
        if not self.ws.closed:
            __ = await self.ws.close(code=code, message=message.encode("utf-8"))

    async def _read(self, on_message: MessageHandler | None) -> None:
        """Reads the viewer's messages until it closes. Any message counts as a sign of life."""
        while True:
            msg = await self.ws.receive()
            if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                return
            self.last_seen = time.monotonic()
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if not isinstance(data, dict) or data.get("type") == "pong" or on_message is None:
                continue
            try:
                await on_message(data)
            except ConnectionError:
                return
            except Exception:
                logger.exception("A live viewer's message failed")

    async def pump(self, q: asyncio.Queue[Outgoing | None], on_message: MessageHandler | None = None) -> bool:
        """Sends the queue's events until it ends, the viewer leaves, or it stops answering.

        Args:
            q: The viewer's queue of events, or of messages already encoded; None ends it.
            on_message: Called with each message from the viewer other than `pong`.

        Returns:
            True if the queue ended (the caller decides how to close), False if
            the viewer is gone or timed out (the socket is closed).
        """
        reader = asyncio.create_task(self._read(on_message))
        getter: asyncio.Future[Outgoing | None] | None = None
        last_ping = time.monotonic()
        try:
            while True:
                if getter is None:
                    getter = asyncio.ensure_future(q.get())
                now = time.monotonic()
                wait = max(0.0, min(last_ping + self.ping_s, self.last_seen + self.timeout_s) - now)
                done, _ = await asyncio.wait({getter, reader}, timeout=wait,
                                             return_when=asyncio.FIRST_COMPLETED)
                if getter in done:
                    event = getter.result()
                    getter = None
                    if event is None:
                        return True
                    if isinstance(event, str):
                        await self.send_text(event)
                    else:
                        await self.send(*event)
                if reader in done or self.ws.closed:
                    return False
                now = time.monotonic()
                if now - self.last_seen >= self.timeout_s:
                    self.timed_out = True
                    await self.close(TIMED_OUT, "No answer")
                    return False
                if now - last_ping >= self.ping_s:
                    last_ping = now
                    await self.send("ping")
        except ConnectionError:
            return False
        finally:
            if getter is not None:
                getter.cancel()
            reader.cancel()
            try:
                await reader
            except (asyncio.CancelledError, Exception):
                pass
