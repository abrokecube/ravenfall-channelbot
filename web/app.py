"""The public site: live `!ask` conversations at `/s/<thread_id>`.

It binds to 127.0.0.1 and is reached through a Cloudflare Tunnel, so the
client's address comes from `CF-Connecting-IP`. There is no login: a
conversation's link is its random 12-hex thread id, and the site answers only
ids of that shape that are in its index (or queued in the bot's live state).
Viewers never cause bot work: pages come from the transcripts on disk and the
snapshots the bot pushes.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiohttp import web

from web.conversations import (
    KEEPALIVE_S,
    RenderCache,
    View,
    WatcherHub,
    build_view,
    state_event,
)
from web.index import THREAD_ID_RE, TranscriptIndex
from web.push import PushStore

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
INDEX_REFRESH_S = 2.0
MAX_SSE_TOTAL = 200
MAX_SSE_PER_IP = 4
REQUESTS_PER_MINUTE = 120
MAX_REQUEST_BYTES = 1024
SSE_RETRY_MS = 3000

CSP = (
    "default-src 'none'; script-src 'self'; connect-src 'self'; img-src 'self'; "
    "style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


@dataclass
class SiteConfig:
    transcripts_dir: str
    retention_days: int = 30


def client_ip(request: web.Request) -> str:
    return request.headers.get("CF-Connecting-IP", "").strip() or (request.remote or "?")


class Limits:
    """Per-IP request rate and live-update connection caps."""

    def __init__(self, *, per_minute: int = REQUESTS_PER_MINUTE, sse_total: int = MAX_SSE_TOTAL,
                 sse_per_ip: int = MAX_SSE_PER_IP):
        self.per_minute = per_minute
        self.sse_total = sse_total
        self.sse_per_ip = sse_per_ip
        self._hits: dict[str, deque[float]] = {}
        self.sse: dict[str, int] = {}
        self._last_prune = time.monotonic()

    def allow_request(self, ip: str) -> bool:
        now = time.monotonic()
        if now - self._last_prune > 60:
            self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] < 60}
            self._last_prune = now
        hits = self._hits.setdefault(ip, deque())
        while hits and now - hits[0] >= 60:
            hits.popleft()
        if len(hits) >= self.per_minute:
            return False
        hits.append(now)
        return True

    def open_sse(self, ip: str) -> bool:
        if sum(self.sse.values()) >= self.sse_total or self.sse.get(ip, 0) >= self.sse_per_ip:
            return False
        self.sse[ip] = self.sse.get(ip, 0) + 1
        return True

    def close_sse(self, ip: str) -> None:
        n = self.sse.get(ip, 0) - 1
        if n > 0:
            self.sse[ip] = n
        else:
            self.sse.pop(ip, None)


# Pages


def _page(title: str, body: str, *, top_left: str, top_right: str = "", script: bool = False) -> str:
    t = html.escape(title)
    js = '\n    <script src="/static/live.js" defer></script>' if script else ""
    return f"""<!DOCTYPE html>
<html lang="en">

<head>
    <meta charset="UTF-8">
    <meta name="robots" content="noindex,noarchive,nofollow">
    <meta name="referrer" content="no-referrer">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="color-scheme" content="dark light">
    <title>{t}</title>
    <link rel="icon" href="/favicon.ico">
    <link rel="stylesheet" href="/static/theme.css">
    <link rel="stylesheet" href="/static/site.css">{js}
</head>

<body>
    <div class="top-bar-hover">
        <div class="top-bar single-line">
            <div class="left item-title-wrap">{top_left}</div>
            <div class="right">{top_right}</div>
        </div>
    </div>
{body}
</body>

</html>
"""


def not_found_page(retention_days: int) -> str:
    body = f"""    <main class="simple-page">
        <h1>¯\\_(ツ)_/¯</h1>
        <p>This conversation isn't available. Conversations are kept for {retention_days} days,
        so it may have ended before that, or the link is wrong.</p>
    </main>"""
    return _page("Not found", body, top_left='<span>404</span>', top_right='<a href="/" class="button">[home]</a>')


def home_page() -> str:
    body = """    <main class="simple-page">
        <h1>Ravenfall towns</h1>
        <p>Live <code>!ask</code> conversations open from the links the bot posts in chat.</p>
    </main>"""
    return _page("Ravenfall towns", body, top_left='<span class="item-title">Ravenfall towns</span>')


def _badge(view: View) -> tuple[str, str]:
    if view.waiting:
        return "waiting", "[finished]"
    if not view.live:
        return "finished", "[finished]"
    if not view.known:
        return "unknown", "[live?]"
    return "live", "[live]"


def conversation_page(thread_id: str, view: View) -> str:
    state, label = _badge(view)
    status = html.escape(view.status)
    body = f"""    <main class="markdown-content conversation" id="conversation"
        data-events="/s/{thread_id}/events" data-live="{'1' if view.following else '0'}">
        <h1 id="conv-title">{html.escape(view.title)}</h1>
        <p class="live-status" id="live-status" data-state="{state}"{'' if status else ' hidden'}>{status}</p>
        {view.body_html()}
        <p class="muted page-note">Times are UTC.</p>
    </main>"""
    top_left = f'<span class="item-title" id="bar-title" title="{html.escape(view.title)}">{html.escape(view.title)}</span>'
    top_right = f'<span class="info live-badge" id="live-badge" data-state="{state}">{label}</span>'
    return _page(view.title, body, top_left=top_left, top_right=top_right, script=view.following)


# The app


class Site:
    def __init__(self, config: SiteConfig, store: PushStore, *, limits: Limits | None = None,
                 index: TranscriptIndex | None = None, keepalive_s: float = KEEPALIVE_S,
                 index_refresh_s: float = INDEX_REFRESH_S):
        self.config = config
        self.store = store
        self.index = index or TranscriptIndex(config.transcripts_dir)
        self.hub = WatcherHub(self.index, store)
        self.renders = RenderCache()
        self.limits = limits or Limits()
        self.keepalive_s = keepalive_s
        self.index_refresh_s = index_refresh_s
        self._refresher: asyncio.Task[None] | None = None

    def app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_REQUEST_BYTES, middlewares=[self._middleware])
        app.router.add_get("/", self.home)
        app.router.add_get("/s/{thread_id}", self.conversation)
        app.router.add_get("/s/{thread_id}/events", self.events)
        app.router.add_get("/favicon.ico", self.favicon)
        app.router.add_static("/static/", STATIC_DIR, show_index=False, follow_symlinks=False)
        app.on_startup.append(self._startup)
        app.on_cleanup.append(self._cleanup)
        return app

    async def _startup(self, _app: web.Application) -> None:
        await asyncio.to_thread(self.index.refresh)
        self.hub.start()
        self._refresher = asyncio.create_task(self._refresh_loop(), name="site-index")

    async def _cleanup(self, _app: web.Application) -> None:
        if self._refresher is not None:
            self._refresher.cancel()
        self.hub.stop()

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self.index_refresh_s)
            try:
                if await asyncio.to_thread(self.index.refresh):
                    self.hub.poke_all()
            except Exception:
                logger.exception("Index refresh failed")

    @web.middleware
    async def _middleware(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if request.method not in ("GET", "HEAD"):
            return web.Response(status=405, text="Method not allowed", headers={"Allow": "GET, HEAD"})
        if request.content_length:
            return web.Response(status=413, text="Request body not allowed")
        if not self.limits.allow_request(client_ip(request)):
            return web.Response(status=429, text="Too many requests", headers={"Retry-After": "60"})
        try:
            response = await handler(request)
        except web.HTTPNotFound:
            response = self._not_found()
        except web.HTTPMethodNotAllowed:
            response = web.Response(status=405, text="Method not allowed")
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        if request.path.startswith("/static/") or request.path == "/favicon.ico":
            response.headers.setdefault("Cache-Control", "public, max-age=3600")
        else:
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    def _not_found(self) -> web.Response:
        return web.Response(status=404, text=not_found_page(self.config.retention_days), content_type="text/html")

    async def home(self, _request: web.Request) -> web.Response:
        return web.Response(text=home_page(), content_type="text/html")

    async def favicon(self, _request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC_DIR / "favicon.ico")

    def _thread_id(self, request: web.Request) -> str | None:
        thread_id = request.match_info.get("thread_id", "")
        return thread_id if THREAD_ID_RE.match(thread_id) else None

    def _queued_only(self, thread_id: str) -> bool:
        """Whether the bot's live state names this thread (a job queued before any transcript exists)."""
        payload = self.store.get("ai.jobs", "all")
        if not isinstance(payload, dict):
            return False
        return any(
            isinstance(j, dict) and thread_id in (j.get("thread_ids") or ())
            for j in payload.get("jobs") or ()
        ) or any(isinstance(a, dict) and a.get("thread_id") == thread_id for a in payload.get("asks") or ())

    async def view(self, thread_id: str) -> View | None:
        """The conversation's view, or None if this id isn't one."""
        if not self.index.known(thread_id) and not self._queued_only(thread_id):
            return None
        cached = self.renders.get(thread_id, self.index, self.hub.parse_cache)
        if cached is not None:
            return cached
        view = await asyncio.to_thread(build_view, thread_id, self.index, self.hub.parse_cache, self.store)
        if not view.found:
            return None
        self.renders.put(thread_id, view)
        return view

    async def conversation(self, request: web.Request) -> web.Response:
        thread_id = self._thread_id(request)
        view = await self.view(thread_id) if thread_id else None
        if view is None:
            return self._not_found()
        return web.Response(text=conversation_page(thread_id, view), content_type="text/html")

    async def events(self, request: web.Request) -> web.StreamResponse:
        thread_id = self._thread_id(request)
        if thread_id is None or (not self.index.known(thread_id) and not self._queued_only(thread_id)):
            return web.Response(status=404, text="Not found")
        cached = self.renders.get(thread_id, self.index, self.hub.parse_cache)
        ip = client_ip(request)
        if cached is None and not self.limits.open_sse(ip):
            return web.Response(status=429, text="Too many live connections", headers={"Retry-After": "30"})
        try:
            resp = web.StreamResponse(headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            })
            await resp.prepare(request)
            await resp.write(f"retry: {SSE_RETRY_MS}\n\n".encode())
            if cached is not None:
                await _send(resp, *state_event(cached))
                await _send(resp, "done", {})
                return resp
            await self._follow(resp, thread_id)
            return resp
        except (ConnectionError, asyncio.CancelledError):
            return resp
        finally:
            if cached is None:
                self.limits.close_sse(ip)

    async def _follow(self, resp: web.StreamResponse, thread_id: str) -> None:
        watcher = self.hub.watcher(thread_id)
        q, view = await watcher.subscribe()
        try:
            if view is None or not view.found:
                await _send(resp, "gone", {})
                return
            await _send(resp, *state_event(view))
            if not view.following:
                self.renders.put(thread_id, view)
                await _send(resp, "done", {})
                return
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), self.keepalive_s)
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
                    continue
                if event is None:
                    # Finished, or this viewer fell behind and reconnects for a fresh state.
                    final = watcher.view
                    if watcher.done and final is not None and not final.following:
                        self.renders.put(thread_id, final)
                    return
                await _send(resp, *event)
        finally:
            watcher.unsubscribe(q)


async def _send(resp: web.StreamResponse, event: str, data: dict[str, Any]) -> None:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    await resp.write(f"event: {event}\ndata: {payload}\n\n".encode("utf-8"))
