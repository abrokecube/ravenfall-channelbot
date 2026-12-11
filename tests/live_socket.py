"""Reading the site's live sockets (`web/livesocket.py`) in tests."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable

from aiohttp import ClientWebSocketResponse, WSMsgType

Message = tuple[str, dict[str, Any]]


async def ws_messages(ws: ClientWebSocketResponse, *, until: str | None = None, count: int | None = None,
                      timeout: float = 5.0, answer: bool = True, pings: bool = False) -> list[Message]:
    """Reads messages until one named `until`, `count` of them, or the socket closes.

    Args:
        ws: The test client's socket.
        until: Stop after a message of this type.
        count: Stop after this many messages.
        timeout: Give up (asyncio.TimeoutError) after this long.
        answer: Answer pings with a pong, as the page does.
        pings: Count and return the pings too.

    Returns:
        The messages read, as (type, data).
    """
    out: list[Message] = []
    deadline = time.monotonic() + timeout
    while count is None or len(out) < count:
        msg = await ws.receive(timeout=max(0.01, deadline - time.monotonic()))
        if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
            return out
        assert msg.type == WSMsgType.TEXT, msg
        message = json.loads(msg.data)
        if message["type"] == "ping":
            if answer:
                await ws.send_json({"type": "pong"})
            if not pings:
                continue
        out.append((message["type"], message.get("data", {})))
        if message["type"] == until:
            return out
    return out


async def closed(ws: ClientWebSocketResponse, timeout: float = 5.0) -> int | None:
    """Reads to the end of the socket, answering pings, and returns its close code."""
    await ws_messages(ws, timeout=timeout)
    if not ws.closed:
        __ = await asyncio.wait_for(ws.receive(), timeout)
    return ws.close_code


async def until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    """Waits for `predicate()` to hold."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.02)
