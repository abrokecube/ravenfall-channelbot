"""The aiohttp sessions behind the bot's HTTP clients.

There is one session per event loop, because a session can only be used on the
loop it was made on. The bot has several: twitchAPI runs chat and each EventSub
websocket on its own thread and loop, and commands run on those loops. Sessions
are created on first use and `close_session()` ends them at shutdown.

`get_session()` gives each request its own connection (`force_close`). The game's
query server hasn't been tested with reused connections, and a failed query can
restart a town. There is no connection limit, because the middleman must not be
throttled and long waits on it or on WebOps must not hold up other requests.
Cookies were never kept between calls, so they aren't kept here either.

`get_keepalive_session()` is the same but keeps connections open between
requests. It is for Prometheus, which the player feed asks every few seconds:
a new TCP connection for each of those adds latency for nothing. And for GitHub,
where the first download of the item pictures is about 1,600 requests in a row.

The default timeout is aiohttp's. Pass `timeout=` on a request to change it.
"""

from __future__ import annotations

import asyncio

import aiohttp

_sessions: dict[asyncio.AbstractEventLoop, aiohttp.ClientSession] = {}
_keepalive_sessions: dict[asyncio.AbstractEventLoop, aiohttp.ClientSession] = {}


def _loop_session(
    sessions: dict[asyncio.AbstractEventLoop, aiohttp.ClientSession], *, force_close: bool,
) -> aiohttp.ClientSession:
    """This loop's session in `sessions`, made on first use; sessions of closed loops are dropped."""
    loop = asyncio.get_running_loop()
    session = sessions.get(loop)
    if session is not None and not session.closed:
        return session
    for other_loop in list(sessions):
        if other_loop.is_closed():
            sessions.pop(other_loop).detach()
    session = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=0, force_close=force_close),
        cookie_jar=aiohttp.DummyCookieJar(),
    )
    sessions[loop] = session
    return session


def get_session() -> aiohttp.ClientSession:
    """Returns this event loop's session, one connection per request. Must be called from a running event loop."""
    return _loop_session(_sessions, force_close=True)


def get_keepalive_session() -> aiohttp.ClientSession:
    """Returns this event loop's session that reuses connections (for Prometheus and GitHub).

    Must be called from a running event loop. Never use it for game queries.
    """
    return _loop_session(_keepalive_sessions, force_close=False)


async def close_session() -> None:
    """Ends every session. Call it once the other loops have stopped.

    A session can't be closed from another loop, so theirs are only detached.
    """
    loop = asyncio.get_running_loop()
    sessions = [*_sessions.items(), *_keepalive_sessions.items()]
    _sessions.clear()
    _keepalive_sessions.clear()
    for session_loop, session in sessions:
        if session_loop is loop:
            await session.close()
        else:
            session.detach()
