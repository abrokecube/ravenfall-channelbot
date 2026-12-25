"""The public site: live `!ask` conversations at `/s/<thread_id>`, and the
documents `!ask` publishes at `/d/<doc_id>`.

It binds to 127.0.0.1 and is reached through a Cloudflare Tunnel, so the
client's address comes from `CF-Connecting-IP`. There is no login: a
conversation's link is its random 12-hex thread id, and the site answers only
ids of that shape that are in its index (or queued in the bot's live state).
Viewers never cause bot work: pages come from the transcripts on disk and the
snapshots the bot pushes.

Documents come from the bot's `DocumentStore` folder (`bot/ai_help/doc_store.py`)
and are rendered by `web/doc_render.py`. Their widgets are served at
`/d/<doc_id>/w/<widget_id>` with a CSP `sandbox` and are framed with
`sandbox="allow-scripts"`, so a widget's script never runs with the site's origin.
A document's earlier revisions are at `/d/<doc_id>/v/<n>`, the changes between
two at `/d/<doc_id>/diff/<a>..<b>`, and the list at `/d/<doc_id>/history`.

`!aisessions` pages (saved filters, kept live for a day) are at `/h/<id>`
(`web/history.py`), and `!aimemories` pages at `/m/<id>` (`web/memories.py`),
both from files the bot writes in the documents folder.

The bot's command list (`!help`) is at `/help` and `/help/all`, from the
`help.json` the bot saves (`bot/helppage.py`) and `web/help_render.py`.

Each town's live player list (`!playerlist`) is at `/p/<town>`, from the
`players` snapshots the bot pushes while someone watches (`web/players.py`).

The item reference is at `/items` and each item's page at `/items/<slug>`,
from the `items.json` the bot saves (`bot/itemref.py`) and `web/items.py`.

The live pages (`/s/`, `/h/` and `/p/`) get their updates over a WebSocket at
`<page>/events` (`web/livesocket.py`), with a ping the page must answer so a
viewer that's gone is closed even when `cloudflared` doesn't pass the close on.

With `KICK_ENABLED`, Kick posts its events to `/kick/webhook` (`web/kick.py`).
It's the only path that takes a POST.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import time
from collections import OrderedDict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import web

from bot.ai_help.doc_markdown import ANCHOR_RE, document_sections, section_anchors
from bot.ai_help.doc_store import DOC_ID_RE, WIDGET_ID_RE, DocumentStore, PublishedDocument, PublishedWidget
from bot.ai_help.history_pages import HistoryStore
from bot.ai_help.memory_pages import MemoryPages
from bot.helppage import help_stamp, load_help
from bot.itempictures import PICTURE_FILE_RE, pictures_dir
from web.conversations import (
    RenderCache,
    View,
    WatcherHub,
    build_view,
    state_event,
)
from web.doc_render import (
    RENDER_VERSION,
    VIEW_DIFF,
    VIEW_REVISION,
    DocView,
    RevisionRow,
    diff_lines,
    diff_source_page,
    doc_not_found_page,
    doc_page,
    history_page as doc_history_page,
    render_document,
    render_widget,
)
from web.convo_render import FILE_KEY_RE, Linker, file_key, read_step, step_detail_html
from web.history import build_history, history_not_found_page, history_page, history_watcher
from web.history import state_event as history_state_event
from web.memories import memories_not_found_page, memories_page
from web.help_render import HELP_RENDER_VERSION, help_missing_page, help_page
from web.index import THREAD_ID_RE, TranscriptIndex
from web.kick import WEBHOOK_PATH, KickWebhook
from web.items import (
    ITEMS_RENDER_VERSION,
    ItemReference,
    StockHub,
    data_response_parts,
    item_not_found_page,
    items_missing_page,
    items_page,
)
from web.players import DEFAULT_RANGE, HISTORY_RANGES, TOWN_RE, PlayerHub, players_not_found_page, players_page
from web.livesocket import (
    CLOSE_TIMEOUT_S,
    PING_INTERVAL_S,
    PONG_TIMEOUT_S,
    RESYNC,
    LiveSocket,
    new_socket,
    origin_allowed,
    refuse,
    wants_websocket,
)
from web.push import PushStore
from web.pages import page as _page

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
INDEX_REFRESH_S = 2.0
MAX_LIVE_TOTAL = 200
# Four towns' player lists and a few conversations; a gone viewer's slot is freed
# within PONG_TIMEOUT_S.
MAX_LIVE_PER_IP = 12
REQUESTS_PER_MINUTE = 120
# `/items` character lookups per IP per minute (each is a RavenNest read for the bot).
LOOKUPS_PER_MINUTE = 12
_LOOKUP_LOGIN_RE = re.compile(r"^@?[A-Za-z0-9][A-Za-z0-9_]{2,24}$")
_LOOKUP_KEY_RE = re.compile(r"^[a-z2-7]{8}$")  # bot/viewerlookup.py KEY_RE
MAX_REQUEST_BYTES = 1024

CSP = (
    "default-src 'none'; script-src 'self'; connect-src 'self'; img-src 'self'; "
    "style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
DOC_CSP = (
    "default-src 'none'; script-src 'self'; connect-src 'none'; img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; "
    "frame-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
RAW_CSP = "default-src 'none'; sandbox"
DOC_CACHE_SIZE = 256
# Vendored libraries: widgets load them from an opaque origin, so their fonts need CORS.
VENDOR_PREFIX = "/static/vendor/"
# The bot's item pictures (`bot/itempictures.py`).
PICTURE_PREFIX = "/items/img/"


def widget_csp(origin: str) -> str:
    """The CSP of a widget page.

    Its frame's origin is opaque (`sandbox` without `allow-same-origin`), so
    `'self'` would match nothing: the vendored libraries are allowed by the
    site's full origin. The `sandbox` directive keeps the origin opaque even
    when the widget's URL is opened on its own.

    Args:
        origin: The site's origin, like `https://rf.borkedcube.moe`.

    Returns:
        The header value.
    """
    vendor = f"{origin.rstrip('/')}{VENDOR_PREFIX}"
    return (
        f"default-src 'none'; script-src 'unsafe-inline' {vendor}; "
        f"style-src 'unsafe-inline' {vendor} https://fonts.googleapis.com; "
        f"font-src {vendor} https://fonts.gstatic.com; img-src data:; connect-src 'none'; frame-src 'none'; "
        "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'; sandbox allow-scripts"
    )


@dataclass
class SiteConfig:
    """The site's settings.

    Attributes:
        transcripts_dir: The `!ask` transcripts folder.
        retention_days: How long conversations are kept.
        docs_dir: The published documents folder, or empty for no documents.
        public_url: The site's public origin (`SITE_PUBLIC_URL`), for widget
            pages; empty to use the request's own scheme and host.
        help_path: The bot's `help.json` (`site_help_path`), or empty for no `/help`.
        items_path: The bot's `items.json` (`site_items_path`), or empty for no `/items`. The
            item pictures are in the folder next to it.
    """

    transcripts_dir: str
    retention_days: int = 30
    docs_dir: str = ""
    public_url: str = ""
    help_path: str = ""
    items_path: str = ""


@dataclass(frozen=True)
class DocRender:
    """A rendered document page, valid while its files' stamp is unchanged.

    Attributes:
        stamp: The stamp of the files it was made from.
        doc: The revision it shows.
        page: The page's HTML.
        etag: Its ETag.
    """

    stamp: tuple[Any, ...]
    doc: PublishedDocument
    page: str
    etag: str


class DocRenderCache:
    """The last `DOC_CACHE_SIZE` rendered document pages, checked against their files' stamps.

    Keys are the document id for its latest revision, and `<doc_id>@<page>`
    for its other pages (an earlier revision, a diff, its history).
    """

    def __init__(self, size: int = DOC_CACHE_SIZE):
        self.size = size
        self._items: OrderedDict[str, DocRender] = OrderedDict()

    def get(self, doc_id: str, stamp: tuple[Any, ...]) -> DocRender | None:
        """The cached render, or None if there's none or the file changed since."""
        item = self._items.get(doc_id)
        if item is None or item.stamp != stamp:
            return None
        self._items.move_to_end(doc_id)
        return item

    def put(self, doc_id: str, item: DocRender) -> None:
        """Cache a render, dropping the least recently used beyond `size`."""
        self._items[doc_id] = item
        self._items.move_to_end(doc_id)
        while len(self._items) > self.size:
            __ = self._items.popitem(last=False)

    def __len__(self) -> int:
        return len(self._items)


def _etag(*parts: object) -> str:
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:20]
    return f'"{digest}"'


def _not_modified(request: web.Request, etag: str) -> bool:
    header = request.headers.get("If-None-Match", "").strip()
    if not header:
        return False
    return header == "*" or any(tag.strip().removeprefix("W/") == etag for tag in header.split(","))


def client_ip(request: web.Request) -> str:
    return request.headers.get("CF-Connecting-IP", "").strip() or (request.remote or "?")


class Limits:
    """Per-IP request rate and live-update connection caps."""

    def __init__(self, *, per_minute: int = REQUESTS_PER_MINUTE, live_total: int = MAX_LIVE_TOTAL,
                 live_per_ip: int = MAX_LIVE_PER_IP):
        self.per_minute = per_minute
        self.live_total = live_total
        self.live_per_ip = live_per_ip
        self._hits: dict[str, deque[float]] = {}
        # ip -> its open live connections
        self.live: dict[str, int] = {}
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

    def open_live(self, ip: str) -> bool:
        """Takes a live connection slot for `ip`, or returns False when it or the site is at its cap."""
        if sum(self.live.values()) >= self.live_total or self.live.get(ip, 0) >= self.live_per_ip:
            return False
        self.live[ip] = self.live.get(ip, 0) + 1
        return True

    def close_live(self, ip: str) -> None:
        """Frees a slot `open_live` took."""
        n = self.live.get(ip, 0) - 1
        if n > 0:
            self.live[ip] = n
        else:
            __ = self.live.pop(ip, None)


# Pages


def not_found_page(retention_days: int) -> str:
    body = f"""    <main class="simple-page">
        <h1>¯\\_(ツ)_/¯</h1>
        <p>This conversation isn't available. Conversations are kept for {retention_days} days,
        so it may have expired or the link may be wrong.</p>
    </main>"""
    return _page("Not found", body, top_left='<span>404</span>', top_right='<a href="/" class="button">[home]</a>')


# Where a town's channel is on each platform. A town has the same name on all of them.
_CHANNEL_URLS = {"twitch": "https://twitch.tv/", "kick": "https://kick.com/"}


def _channel_links(town: str, platforms: Iterable[str]) -> str:
    """Links to a town's channel on each platform it streams on."""
    return "".join(
        f'<a class="button home-ext" href="{_CHANNEL_URLS[platform]}{html.escape(town, quote=True)}"'
        f' target="_blank" rel="noopener noreferrer">[{platform}]</a>'
        for platform in platforms if platform in _CHANNEL_URLS
    )


def home_page(towns: Iterable[str] | None = None,
              platforms: Mapping[str, Iterable[str]] | None = None) -> str:
    """The site's homepage: town player lists, Twitch and Kick links, the command list and the item reference.

    Args:
        towns: The towns the bot runs, or None before the bot has connected.
        platforms: Where each town streams. A town that isn't in it is on Twitch (an older bot).

    Returns:
        The page's HTML.
    """
    names = sorted({t for t in towns or () if TOWN_RE.match(t)})
    platforms = platforms or {}
    if names:
        rows = "\n".join(
            f'                <li class="home-row">'
            f'<a class="home-link" href="/p/{html.escape(name, quote=True)}">'
            f'<span class="home-name">{html.escape(name)}</span>'
            f'<span class="muted home-path">/p/{html.escape(name)}</span></a>'
            f'{_channel_links(name, platforms.get(name, ("twitch",)))}</li>'
            for name in names
        )
        towns_html = f'            <ul class="home-list">\n{rows}\n            </ul>'
    else:
        towns_html = '            <p class="muted home-empty">No towns connected yet.</p>'
    body = f"""    <main class="simple-page home">
        <h1>Ravenfall towns</h1>
        <p class="muted home-lead">Live player lists and bot commands.</p>
        <section class="home-section">
            <h2>Towns</h2>
{towns_html}
        </section>
        <section class="home-section">
            <h2>Reference</h2>
            <ul class="home-list">
                <li class="home-row"><a class="home-link" href="/help"><span class="home-name">Bot commands</span><span class="muted home-path">/help</span></a></li>
                <li class="home-row"><a class="home-link" href="/items"><span class="home-name">Items and stock</span><span class="muted home-path">/items</span></a></li>
            </ul>
        </section>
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
        <p class="muted page-note" id="time-note">Times shown in UTC.</p>
    </main>"""
    top_left = f'<span class="item-title" id="bar-title" title="{html.escape(view.title)}">{html.escape(view.title)}</span>'
    # conv.js points it at the !aisessions page this browser last opened, if any.
    top_right = ('<a class="button" id="back-list" href="#" hidden>[← sessions]</a>'
                 f'<span class="info live-badge" id="live-badge" data-state="{state}">{label}</span>')
    return _page(view.title, body, top_left=top_left, top_right=top_right,
                 scripts=("conv.js", "tabs.js", "socket.js", "live.js") if view.following else ("conv.js", "tabs.js"))


# The app


class Site:
    def __init__(self, config: SiteConfig, store: PushStore, *, limits: Limits | None = None,
                 index: TranscriptIndex | None = None, keepalive_s: float = PING_INTERVAL_S,
                 pong_timeout_s: float = PONG_TIMEOUT_S, close_timeout_s: float = CLOSE_TIMEOUT_S,
                 index_refresh_s: float = INDEX_REFRESH_S,
                 set_demand: Callable[[str, set[str]], None] | None = None,
                 lookup: Callable[..., Awaitable[dict[str, Any] | None]] | None = None,
                 kick: KickWebhook | None = None):
        self.config = config
        self.store = store
        self.index = index or TranscriptIndex(config.transcripts_dir)
        self.hub = WatcherHub(self.index, store)
        self.players = PlayerHub(store, set_demand)
        self.renders = RenderCache()
        self.docs = DocumentStore(config.docs_dir) if config.docs_dir else None
        self.history = HistoryStore(Path(config.docs_dir) / "history") if config.docs_dir else None
        self.memory_pages = MemoryPages(Path(config.docs_dir) / "memories") if config.docs_dir else None
        self.site_host = config.public_url.split("://", 1)[-1].strip("/").lower() if config.public_url else ""
        self._doc_titles: OrderedDict[str, tuple[tuple[int, int], str | None]] = OrderedDict()
        self.hub.linker = self.linker()
        self.doc_renders = DocRenderCache()
        # show_all -> (file stamp, page, etag): the help file changes only when the bot's commands do.
        self._help_renders: dict[bool, tuple[tuple[int, int], str, str]] = {}
        self.item_ref = ItemReference(config.items_path or None)
        self.stock = StockHub(store, set_demand)
        self.limits = limits or Limits()
        # `/items` viewer lookups: the push listener's `lookup`, and their own rate per IP.
        self.lookup = lookup
        self.lookup_limits = Limits(per_minute=LOOKUPS_PER_MINUTE)
        self.kick = kick
        # How often live viewers are pinged, how long one may stay silent, and
        # how long closing waits for its close frame.
        self.keepalive_s = keepalive_s
        self.pong_timeout_s = pong_timeout_s
        self.close_timeout_s = close_timeout_s
        self.index_refresh_s = index_refresh_s
        self._refresher: asyncio.Task[None] | None = None

    def app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_REQUEST_BYTES, middlewares=[self._middleware])
        app.router.add_get("/", self.home)
        app.router.add_get("/s/{thread_id}", self.conversation)
        app.router.add_get("/s/{thread_id}/events", self.events)
        app.router.add_get("/s/{thread_id}/step/{file_key}/{line}", self.step)
        app.router.add_get("/d/{doc_id}", self.document)
        app.router.add_get("/d/{doc_id}/raw", self.document_raw)
        app.router.add_get("/d/{doc_id}/w/{widget_id}", self.widget)
        app.router.add_get("/d/{doc_id}/history", self.document_history)
        app.router.add_get("/d/{doc_id}/v/{rev}", self.document_revision)
        app.router.add_get("/d/{doc_id}/v/{rev}/raw", self.document_revision_raw)
        app.router.add_get("/d/{doc_id}/v/{rev}/w/{widget_id}", self.revision_widget)
        app.router.add_get("/d/{doc_id}/diff/{span}", self.document_diff)
        app.router.add_get("/d/{doc_id}/anchor/{anchor}", self.document_anchor)
        app.router.add_get("/h/{page_id}", self.history_page)
        app.router.add_get("/h/{page_id}/events", self.history_events)
        app.router.add_get("/m/{page_id}", self.memories)
        app.router.add_get("/help", self.help)
        app.router.add_get("/help/all", self.help_all)
        app.router.add_get("/items", self.items)
        app.router.add_get("/items/data.json", self.items_data)
        app.router.add_get("/items/events", self.items_events)
        app.router.add_get(PICTURE_PREFIX + "{name}", self.item_picture)
        app.router.add_get("/items/{slug}", self.item)
        app.router.add_get("/p/{town}", self.player_list)
        app.router.add_get("/p/{town}/events", self.player_events)
        app.router.add_get("/favicon.ico", self.favicon)
        app.router.add_static("/static/", STATIC_DIR, show_index=False, follow_symlinks=False)
        app.on_startup.append(self._startup)
        app.on_cleanup.append(self._cleanup)
        return app

    async def _startup(self, _app: web.Application) -> None:
        await asyncio.to_thread(self.index.refresh)
        self.hub.start()
        self.players.start()
        self.stock.start()
        self._refresher = asyncio.create_task(self._refresh_loop(), name="site-index")

    async def _cleanup(self, _app: web.Application) -> None:
        if self._refresher is not None:
            self._refresher.cancel()
        self.hub.stop()
        self.players.stop()
        self.stock.stop()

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
        if request.method == "POST" and request.path == WEBHOOK_PATH:
            # It has limits of its own: all of Kick's events may come from one address
            if self.kick is None:
                return web.Response(status=404, text="Not found")
            return await self.kick.handle(request, client_ip(request))
        if request.method not in ("GET", "HEAD"):
            return web.Response(status=405, text="Method not allowed", headers={"Allow": "GET, HEAD"})
        if request.content_length:
            return web.Response(status=413, text="Request body not allowed")
        # A document page can load a dozen vendored files at once, and scrolling `/items` loads
        # hundreds of pictures; they're cached and cheap.
        vendor = request.path.startswith(VENDOR_PREFIX)
        free = vendor or request.path.startswith(PICTURE_PREFIX)
        if not free and not self.limits.allow_request(client_ip(request)):
            return web.Response(status=429, text="Too many requests", headers={"Retry-After": "60"})
        try:
            response = await handler(request)
        except web.HTTPNotFound:
            response = self._not_found()
        except web.HTTPMethodNotAllowed:
            response = web.Response(status=405, text="Method not allowed")
        if response.prepared:
            # A live socket: its headers went out with the upgrade.
            return response
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        if vendor:
            response.headers.setdefault("Access-Control-Allow-Origin", "*")
        if request.path.startswith("/static/") or request.path == "/favicon.ico":
            response.headers.setdefault("Cache-Control", "public, max-age=3600")
        else:
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    def _not_found(self) -> web.Response:
        return web.Response(status=404, text=not_found_page(self.config.retention_days), content_type="text/html")

    async def home(self, _request: web.Request) -> web.Response:
        return web.Response(text=home_page(self.players.towns(), self.players.platforms()), content_type="text/html")

    # Documents

    async def doc_render(self, doc_id: str) -> DocRender | None:
        """The document's rendered page, from the cache while its file is unchanged, or None."""
        store = self.docs
        if store is None or not DOC_ID_RE.match(doc_id):
            return None
        stamp = await asyncio.to_thread(store.stamp, doc_id)
        if stamp is None:
            return None
        cached = self.doc_renders.get(doc_id, stamp)
        if cached is not None:
            return cached

        def build() -> DocRender | None:
            doc = store.load(doc_id)
            if doc is None:
                return None
            page = doc_page(doc, render_document(doc))
            return DocRender(stamp=stamp, doc=doc, page=page,
                             etag=_etag(doc.id, doc.revision, doc.updated_at, stamp, RENDER_VERSION))

        item = await asyncio.to_thread(build)
        if item is not None:
            self.doc_renders.put(doc_id, item)
        return item

    def _doc_not_found(self) -> web.Response:
        return web.Response(status=404, text=doc_not_found_page(),
                            content_type="text/html")

    async def document(self, request: web.Request) -> web.Response:
        """`/d/<doc_id>`: a published document."""
        item = await self.doc_render(request.match_info.get("doc_id", ""))
        if item is None:
            return self._doc_not_found()
        headers = _doc_headers(item.etag, DOC_CSP, "no-store")
        if _not_modified(request, item.etag):
            return web.Response(status=304, headers=headers)
        return web.Response(text=item.page, content_type="text/html", headers=headers)

    async def document_raw(self, request: web.Request) -> web.Response:
        """`/d/<doc_id>/raw`: a published document's Markdown."""
        item = await self.doc_render(request.match_info.get("doc_id", ""))
        if item is None:
            return web.Response(status=404, text="Document not found")
        etag = _etag("raw", item.etag)
        headers = _doc_headers(etag, RAW_CSP, "no-store")
        if _not_modified(request, etag):
            return web.Response(status=304, headers=headers)
        return web.Response(text=item.doc.markdown, content_type="text/plain", charset="utf-8", headers=headers)

    async def widget(self, request: web.Request) -> web.Response:
        """`/d/<doc_id>/w/<widget_id>`: one widget's page, for its sandboxed frame."""
        widget_id = request.match_info.get("widget_id", "")
        if not WIDGET_ID_RE.match(widget_id):
            return web.Response(status=404, text="Widget not found")
        item = await self.doc_render(request.match_info.get("doc_id", ""))
        widget = item.doc.widget(widget_id) if item is not None else None
        if item is None or widget is None:
            return web.Response(status=404, text="Widget not found")
        return self._widget_response(request, widget, (item.etag,))

    # Earlier revisions, diffs and history

    async def _cached_page(self, key: str, stamp: tuple[Any, ...],
                           build: Callable[[], DocRender | None]) -> DocRender | None:
        cached = self.doc_renders.get(key, stamp)
        if cached is not None:
            return cached
        item = await asyncio.to_thread(build)
        if item is not None:
            self.doc_renders.put(key, item)
        return item

    def _revision_doc(self, latest: DocRender, rev: int) -> PublishedDocument | None:
        """Revision `rev` of a document: the latest one's, or a kept earlier one (blocking)."""
        if rev == latest.doc.revision:
            return latest.doc
        if rev > latest.doc.revision or self.docs is None:
            return None
        return self.docs.load_revision(latest.doc.id, rev)

    async def revision_render(self, doc_id: str, rev: int) -> tuple[DocRender, DocRender] | None:
        """An earlier revision's page, with the latest revision's render, or None."""
        latest = await self.doc_render(doc_id)
        store = self.docs
        if latest is None or store is None or rev >= latest.doc.revision:
            return None
        rev_stamp = await asyncio.to_thread(store.revision_stamp, doc_id, rev)
        if rev_stamp is None:
            return None
        stamp = (rev_stamp, latest.stamp)

        def build() -> DocRender | None:
            doc = store.load_revision(doc_id, rev)
            if doc is None:
                return None
            view = DocView(kind=VIEW_REVISION, latest=latest.doc.revision)
            page = doc_page(doc, render_document(doc, widget_base=f"/d/{doc_id}/v/{rev}/w/"), view)
            return DocRender(stamp=stamp, doc=doc, page=page,
                             etag=_etag("rev", doc.id, rev, stamp, RENDER_VERSION))

        item = await self._cached_page(f"{doc_id}@v{rev}", stamp, build)
        return (item, latest) if item is not None else None

    @staticmethod
    def _rev(request: web.Request) -> int | None:
        text = request.match_info.get("rev", "")
        return int(text) if text.isdigit() and len(text) <= 9 and int(text) > 0 else None

    async def document_revision(self, request: web.Request) -> web.Response:
        """`/d/<doc_id>/v/<n>`: an earlier revision of a document."""
        doc_id = request.match_info.get("doc_id", "")
        rev = self._rev(request)
        if rev is None:
            return self._doc_not_found()
        found = await self.revision_render(doc_id, rev)
        if found is None:
            latest = await self.doc_render(doc_id)
            if latest is not None and rev == latest.doc.revision:
                return _redirect(f"/d/{doc_id}")
            return self._doc_not_found()
        item = found[0]
        headers = _doc_headers(item.etag, DOC_CSP, "no-store")
        if _not_modified(request, item.etag):
            return web.Response(status=304, headers=headers)
        return web.Response(text=item.page, content_type="text/html", headers=headers)

    async def document_revision_raw(self, request: web.Request) -> web.Response:
        """`/d/<doc_id>/v/<n>/raw`: an earlier revision's Markdown."""
        doc_id = request.match_info.get("doc_id", "")
        rev = self._rev(request)
        latest = await self.doc_render(doc_id)
        doc = (await asyncio.to_thread(self._revision_doc, latest, rev)
               if latest is not None and rev is not None else None)
        if doc is None:
            return web.Response(status=404, text="Document not found")
        etag = _etag("raw", doc.id, doc.revision, doc.updated_at, RENDER_VERSION)
        headers = _doc_headers(etag, RAW_CSP, "no-store")
        if _not_modified(request, etag):
            return web.Response(status=304, headers=headers)
        return web.Response(text=doc.markdown, content_type="text/plain", charset="utf-8", headers=headers)

    async def revision_widget(self, request: web.Request) -> web.Response:
        """`/d/<doc_id>/v/<n>/w/<widget_id>`: a widget as an earlier revision had it."""
        widget_id = request.match_info.get("widget_id", "")
        doc_id = request.match_info.get("doc_id", "")
        rev = self._rev(request)
        latest = await self.doc_render(doc_id)
        doc = (await asyncio.to_thread(self._revision_doc, latest, rev)
               if latest is not None and rev is not None and WIDGET_ID_RE.match(widget_id) else None)
        widget = doc.widget(widget_id) if doc is not None else None
        if doc is None or widget is None:
            return web.Response(status=404, text="Widget not found")
        return self._widget_response(request, widget, ("rev", doc.id, doc.revision, doc.updated_at))

    def _widget_response(self, request: web.Request, widget: PublishedWidget,
                         tag: tuple[Any, ...]) -> web.Response:
        origin = self.config.public_url or f"{request.scheme}://{request.host}"
        etag = _etag("widget", *tag, widget.id, origin, RENDER_VERSION)
        headers = _doc_headers(etag, widget_csp(origin), "no-cache, no-transform")
        if _not_modified(request, etag):
            return web.Response(status=304, headers=headers)
        return web.Response(text=render_widget(widget, static_origin=origin), content_type="text/html",
                            headers=headers)

    async def document_diff(self, request: web.Request) -> web.Response:
        """`/d/<doc_id>/diff/<a>..<b>`: what changed between two revisions.

        The page is revision b with the blocks revision a didn't have marked;
        `?view=source` shows a line diff of their Markdown instead.
        """
        doc_id = request.match_info.get("doc_id", "")
        m = _DIFF_SPAN_RE.match(request.match_info.get("span", ""))
        latest = await self.doc_render(doc_id)
        if m is None or latest is None:
            return self._doc_not_found()
        a, b = int(m.group(1)), int(m.group(2))
        if a >= b or b > latest.doc.revision:
            return self._doc_not_found()
        source = request.query.get("view") == "source"
        stamp = (latest.stamp,)
        latest_rev = latest.doc.revision

        def build() -> DocRender | None:
            old = self._revision_doc(latest, a)
            new = self._revision_doc(latest, b)
            if old is None or new is None:
                return None
            if source:
                page = diff_source_page(latest.doc, old, new, latest_rev)
            else:
                base = f"/d/{doc_id}/w/" if b == latest_rev else f"/d/{doc_id}/v/{b}/w/"
                view = DocView(kind=VIEW_DIFF, latest=latest_rev, compare_from=a,
                               compare_hashes=render_document(old).hashes)
                page = doc_page(new, render_document(new, widget_base=base), view)
            return DocRender(stamp=stamp, doc=new, page=page,
                             etag=_etag("diff", doc_id, a, b, source, stamp, RENDER_VERSION))

        item = await self._cached_page(f"{doc_id}@d{a}..{b}{'s' if source else ''}", stamp, build)
        if item is None:
            return self._doc_not_found()
        headers = _doc_headers(item.etag, DOC_CSP, "no-store")
        if _not_modified(request, item.etag):
            return web.Response(status=304, headers=headers)
        return web.Response(text=item.page, content_type="text/html", headers=headers)

    async def document_history(self, request: web.Request) -> web.Response:
        """`/d/<doc_id>/history`: every revision of a document."""
        doc_id = request.match_info.get("doc_id", "")
        latest = await self.doc_render(doc_id)
        store = self.docs
        if latest is None or store is None:
            return self._doc_not_found()
        stamp = (latest.stamp,)

        def build() -> DocRender | None:
            docs = [d for d in (store.load_revision(doc_id, r) for r in store.revisions(doc_id)
                                if r < latest.doc.revision) if d is not None]
            docs.append(latest.doc)
            rows = [_revision_row(docs[i - 1] if i else None, doc) for i, doc in enumerate(docs)]
            rows.reverse()
            return DocRender(stamp=stamp, doc=latest.doc, page=doc_history_page(latest.doc, rows),
                             etag=_etag("history", doc_id, stamp, RENDER_VERSION))

        item = await self._cached_page(f"{doc_id}@history", stamp, build)
        if item is None:
            return self._doc_not_found()
        headers = _doc_headers(item.etag, DOC_CSP, "no-store")
        if _not_modified(request, item.etag):
            return web.Response(status=304, headers=headers)
        return web.Response(text=item.page, content_type="text/html", headers=headers)

    async def document_anchor(self, request: web.Request) -> web.Response:
        """`/d/<doc_id>/anchor/<anchor>`: the newest revision with that section.

        A section link whose heading was renamed or removed lands here from the
        latest page's note, and goes on to the last revision that had it, or to
        the history page if none did.
        """
        doc_id = request.match_info.get("doc_id", "")
        anchor = request.match_info.get("anchor", "")
        latest = await self.doc_render(doc_id)
        store = self.docs
        if latest is None or store is None:
            return self._doc_not_found()
        if not ANCHOR_RE.match(anchor):
            return _redirect(f"/d/{doc_id}/history")

        def find() -> str:
            if anchor in section_anchors(latest.doc.markdown):
                return f"/d/{doc_id}#{anchor}"
            for rev in reversed(store.revisions(doc_id)):
                doc = store.load_revision(doc_id, rev) if rev < latest.doc.revision else None
                if doc is not None and anchor in section_anchors(doc.markdown):
                    return f"/d/{doc_id}/v/{rev}#{anchor}"
            return f"/d/{doc_id}/history"

        return _redirect(await asyncio.to_thread(find))

    # Conversation lists and memories

    def doc_title(self, doc_id: str) -> str | None:
        """A published document's title, for links to it in chat lines (thread-safe enough: a cache miss reloads)."""
        store = self.docs
        if store is None:
            return None
        stamp = store.stamp(doc_id)
        if stamp is None:
            return None
        hit = self._doc_titles.get(doc_id)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        doc = store.load(doc_id)
        title = doc.title if doc is not None and doc.title else None
        self._doc_titles[doc_id] = (stamp, title)
        while len(self._doc_titles) > DOC_CACHE_SIZE:
            self._doc_titles.popitem(last=False)
        return title

    def linker(self, highlight: str = "") -> Linker:
        return Linker(self.site_host, self.doc_title, highlight)

    def _history_query(self, request: web.Request):
        store = self.history
        return store.load(request.match_info.get("page_id", "")) if store is not None else None

    async def history_page(self, request: web.Request) -> web.Response:
        """`/h/<id>`: an `!aisessions` page."""
        query = await asyncio.to_thread(self._history_query, request)
        if query is None:
            return web.Response(status=404, text=history_not_found_page(), content_type="text/html")
        view = await asyncio.to_thread(
            build_history, query, self.index, self.hub.parse_cache, self.store, linker=self.linker(query.search),
        )
        return web.Response(text=history_page(query.id, view), content_type="text/html")

    async def history_events(self, request: web.Request) -> web.StreamResponse:
        """`/h/<id>/events`: a WebSocket while the page follows new conversations."""
        query = await asyncio.to_thread(self._history_query, request)
        refused = await self._check_live(request, query is not None)
        if refused is not None:
            return refused
        assert query is not None
        ip = client_ip(request)
        if not self.limits.open_live(ip):
            return await self._too_many(request)
        watcher = history_watcher(self.hub, query, self.linker(query.search))
        q = None
        sock: LiveSocket | None = None
        try:
            sock = await self._open_socket(request)
            q, view = await watcher.subscribe()
            if view is None:
                await sock.send("gone", {})
                await sock.close(1000, "Gone")
            elif not view.following:
                await sock.send(*history_state_event(view))
                await sock.send("done", {})
                await sock.close(1000, "Done")
            else:
                await sock.send(*history_state_event(view))
                if await sock.pump(q):
                    await sock.close(*self._ended(watcher))
        except ConnectionError:
            pass
        finally:
            if q is not None:
                watcher.unsubscribe(q)
            self.limits.close_live(ip)
        return sock.ws if sock is not None else web.Response(status=400)

    async def memories(self, request: web.Request) -> web.Response:
        """`/m/<id>`: a channel's (or the global) bot memories, current as of the request."""
        pages = self.memory_pages
        page_id = request.match_info.get("page_id", "")
        page = await asyncio.to_thread(pages.load, page_id) if pages is not None else None
        if page is None:
            return web.Response(status=404, text=memories_not_found_page(), content_type="text/html")
        return web.Response(text=memories_page(page), content_type="text/html")

    # The command list

    async def help_render(self, show_all: bool) -> tuple[str, str] | None:
        """The `/help` (or `/help/all`) page and its ETag, or None when the bot hasn't saved a list."""
        path = self.config.help_path
        if not path:
            return None
        stamp = await asyncio.to_thread(help_stamp, path)
        if stamp is None:
            return None
        cached = self._help_renders.get(show_all)
        if cached is not None and cached[0] == stamp:
            return cached[1], cached[2]

        def build() -> tuple[str, str] | None:
            page = load_help(path)
            if page is None:
                return None
            return help_page(page, show_all=show_all), _etag("help", show_all, stamp, page.updated_at,
                                                             HELP_RENDER_VERSION)

        item = await asyncio.to_thread(build)
        if item is not None:
            self._help_renders[show_all] = (stamp, *item)
        return item

    async def _help_response(self, request: web.Request, show_all: bool) -> web.Response:
        item = await self.help_render(show_all)
        if item is None:
            return web.Response(status=503, text=help_missing_page(), content_type="text/html",
                                headers={"Content-Security-Policy": DOC_CSP, "Retry-After": "60"})
        page, etag = item
        headers = _doc_headers(etag, DOC_CSP, "no-store")
        if _not_modified(request, etag):
            return web.Response(status=304, headers=headers)
        return web.Response(text=page, content_type="text/html", headers=headers)

    async def help(self, request: web.Request) -> web.Response:
        """`/help`: the commands every viewer can use."""
        return await self._help_response(request, False)

    async def help_all(self, request: web.Request) -> web.Response:
        """`/help/all`: every command, the restricted ones badged."""
        return await self._help_response(request, True)

    # The item reference

    async def _items_page(self, request: web.Request, slug: str | None) -> web.Response:
        loaded = await asyncio.to_thread(self.item_ref.load)
        if loaded is None:
            return web.Response(status=503, text=items_missing_page(), content_type="text/html",
                                headers={"Retry-After": "60"})
        if slug is not None and slug not in loaded.items:
            return web.Response(status=404, text=item_not_found_page(), content_type="text/html")
        towns = sorted(t for t in self.players.towns() or () if TOWN_RE.match(t))
        etag = _etag("items", loaded.version, slug or "", ",".join(towns), ITEMS_RENDER_VERSION)
        headers = {"ETag": etag, "Cache-Control": "no-store"}
        if _not_modified(request, etag):
            return web.Response(status=304, headers=headers)
        page = items_page(loaded, towns=towns, slug=slug, events="/items/events", lookup=self.lookup is not None)
        return web.Response(text=page, content_type="text/html", headers=headers)

    async def items(self, request: web.Request) -> web.Response:
        """`/items`: every item, with each town's stock while the bot sends it."""
        return await self._items_page(request, None)

    async def item(self, request: web.Request) -> web.Response:
        """`/items/<slug>`: the same page with one item's panel open."""
        slug = request.match_info.get("slug", "")
        if not _ITEM_SLUG_RE.match(slug):
            return web.Response(status=404, text=item_not_found_page(), content_type="text/html")
        return await self._items_page(request, slug)

    async def items_data(self, request: web.Request) -> web.Response:
        """`/items/data.json?v=<version>`: the item file, gzipped; cached for a day when `v` is current."""
        loaded = await asyncio.to_thread(self.item_ref.load)
        if loaded is None:
            return web.Response(status=503, text="Not available yet", headers={"Retry-After": "60"})
        etag = f'"{loaded.version}"'
        cache = ("public, max-age=86400, immutable" if request.query.get("v") == loaded.version
                 else "no-cache")
        headers = {"ETag": etag, "Cache-Control": cache, "Vary": "Accept-Encoding"}
        if _not_modified(request, etag):
            return web.Response(status=304, headers=headers)
        body, extra = data_response_parts(loaded, request.headers.get("Accept-Encoding", ""))
        return web.Response(body=body, content_type="application/json", headers={**headers, **extra})

    async def item_picture(self, request: web.Request) -> web.StreamResponse:
        """`/items/img/<id>-<size>.webp`: an item's picture. Its id changes with it, so it's cached for good."""
        name = request.match_info.get("name", "")
        path = pictures_dir(self.config.items_path) / name if self.config.items_path else None
        if path is None or not PICTURE_FILE_RE.match(name) or not await asyncio.to_thread(path.is_file):
            return web.Response(status=404, text="No such picture")
        return web.FileResponse(path, headers={
            "Content-Type": "image/webp", "Cache-Control": "public, max-age=31536000, immutable"})

    async def items_events(self, request: web.Request) -> web.StreamResponse:
        """`/items/events`: a WebSocket with each town's `stock`, first all of them, then each as it changes."""
        refused = await self._check_live(request, True)
        if refused is not None:
            return refused
        ip = client_ip(request)
        if not self.limits.open_live(ip):
            return await self._too_many(request)
        q = self.stock.subscribe()
        sock: LiveSocket | None = None
        lookups: list[asyncio.Task[None]] = []
        try:
            sock = await self._open_socket(request)
            live = sock

            async def answer(login: str, key: str | None) -> None:
                reply = await self._look_up(ip, login, key)
                try:
                    await live.send("viewer", reply)
                except ConnectionError:
                    pass

            async def on_message(message: dict[str, Any]) -> None:
                if message.get("type") != "lookup":
                    return
                login = message.get("login")
                if not isinstance(login, str):
                    return
                key = message.get("k")
                # The newest lookup wins: the page shows only the login it asked for last.
                for task in lookups:
                    task.cancel()
                lookups[:] = [asyncio.create_task(answer(login, key if isinstance(key, str) else None))]

            if await sock.pump(q, on_message):
                await sock.close(1001, "Going away")
        except ConnectionError:
            pass
        finally:
            for task in lookups:
                task.cancel()
            self.stock.unsubscribe(q)
            self.limits.close_live(ip)
        return sock.ws if sock is not None else web.Response(status=400)

    async def _look_up(self, ip: str, login: str, key: str | None) -> dict[str, Any]:
        """A `/items` viewer's lookup of `login`: the bot's reply, or why there's none."""
        login = login.strip()
        if not _LOOKUP_LOGIN_RE.match(login):
            return {"login": login.lower(), "error": "That isn't a Twitch username."}
        login = login.lstrip("@").lower()
        if self.lookup is None:
            return {"login": login, "error": "Character lookups are off."}
        if not self.lookup_limits.allow_request(ip):
            return {"login": login, "error": "Too many lookups; wait a minute."}
        reply = await self.lookup(login, key if key and _LOOKUP_KEY_RE.match(key) else None)
        if reply is None:
            return {"login": login, "error": "The bot isn't answering lookups right now; try again soon."}
        reply = dict(reply)
        reply["login"] = login
        return reply

    # Player lists

    def _town(self, request: web.Request) -> str | None:
        town = request.match_info.get("town", "").lower()
        return town if self.players.known(town) else None

    async def player_list(self, request: web.Request) -> web.Response:
        """`/p/<town>`: the town's live player list."""
        town = self._town(request)
        if town is None:
            return web.Response(status=404, text=players_not_found_page(self.players.towns()),
                                content_type="text/html")
        payload = self.players.payload(town)
        page = players_page(town, payload, self.players.state(town), self.players.snapshot_seq(town),
                            towns=self.players.towns())
        return web.Response(text=page, content_type="text/html")

    async def player_events(self, request: web.Request) -> web.StreamResponse:
        """`/p/<town>/events`: a WebSocket with each new payload (`snapshot`, then
        `delta`s), the town's `status` when it changes, and the chosen graph
        range's history.

        The page picks its range with `?range=<seconds>` when it connects and then
        with `{"type": "range", "range": <seconds>}` messages, which don't send the
        payload again; the town's graphs' range likewise with `?town_range=` and
        range messages with `"graphs": "town"`. `?proto=<n>` is the page's protocol: `SLIM_PROTOCOL` or
        later gets the slim format (`web/playerdelta.py`), and with it
        `?seq=<n>`, the number of the payload the page has, skips sending that
        payload again (or sends only the delta from the one before).
        `?range_seq=<n>` and `?town_range_seq=<n>` do the same for the history
        the page has of its graphs' range and of its town graphs' range (see
        `PlayerHub.history_frames`); a page that passes neither gets each
        range's whole history.
        """
        town = self._town(request)
        refused = await self._check_live(request, town is not None)
        if refused is not None:
            return refused
        assert town is not None
        ip = client_ip(request)
        if not self.limits.open_live(ip):
            return await self._too_many(request)
        range_s = _graph_range(request.query.get("range")) or DEFAULT_RANGE
        proto = _query_int(request.query.get("proto")) or 1
        have = _query_int(request.query.get("seq"))
        town_range = _graph_range(request.query.get("town_range")) or DEFAULT_RANGE
        have_history = _query_int(request.query.get("range_seq"))
        have_town_history = _query_int(request.query.get("town_range_seq"))
        q = self.players.subscribe(town, range_s, proto, town_range)
        sock: LiveSocket | None = None
        try:
            sock = await self._open_socket(request)
            await sock.send("status", self.players.state(town))
            first = self.players.snapshot_frame(town, have, proto)
            if first is not None:
                await sock.send_text(first)
            for history in self.players.history_frames(town, q, have_history, have_town_history):
                await sock.send_text(history)

            async def on_message(message: dict[str, Any]) -> None:
                if message.get("type") != "range":
                    return
                new = _graph_range(message.get("range"))
                if new is not None:
                    # Queued, so it goes out after what's queued before it and before what follows.
                    graphs = "town" if message.get("graphs") == "town" else "players"
                    __ = self.players.set_range(town, q, new, graphs)

            if await sock.pump(q, on_message):
                # The site is stopping: the page reconnects to the next one.
                await sock.close(1001, "Going away")
        except ConnectionError:
            pass
        finally:
            self.players.unsubscribe(town, q)
            self.limits.close_live(ip)
        return sock.ws if sock is not None else web.Response(status=400)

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
        view = await asyncio.to_thread(build_view, thread_id, self.index, self.hub.parse_cache, self.store,
                                       linker=self.hub.linker)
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

    async def step(self, request: web.Request) -> web.Response:
        """One tool call's arguments and result, loaded when a viewer opens the step."""
        thread_id = self._thread_id(request)
        key = request.match_info.get("file_key", "")
        number = request.match_info.get("line", "")
        if thread_id is None or not FILE_KEY_RE.match(key) or not number.isdigit() or len(number) > 7:
            return web.Response(status=404, text="Not found")
        path = next((p for p in self.index.files_for(thread_id) if file_key(p) == key), None)
        record = await asyncio.to_thread(read_step, path, int(number)) if path else None
        if record is None:
            return web.Response(status=404, text="Not found")
        # A finished call never changes; a running one does.
        cache = "no-store" if record.get("kind") == "tool_start" else "private, max-age=3600"
        return web.Response(text=step_detail_html(record), content_type="text/html",
                            headers={"Cache-Control": cache})

    async def events(self, request: web.Request) -> web.StreamResponse:
        """`/s/<thread_id>/events`: a WebSocket while the conversation is followed.

        A finished conversation (in the render cache) gets its state and `done`
        without taking a connection slot.
        """
        thread_id = self._thread_id(request)
        found = thread_id is not None and (self.index.known(thread_id) or self._queued_only(thread_id))
        refused = await self._check_live(request, found)
        if refused is not None:
            return refused
        assert thread_id is not None
        cached = self.renders.get(thread_id, self.index, self.hub.parse_cache)
        ip = client_ip(request)
        if cached is None and not self.limits.open_live(ip):
            return await self._too_many(request)
        sock: LiveSocket | None = None
        try:
            sock = await self._open_socket(request)
            if cached is not None:
                await sock.send(*state_event(cached))
                await sock.send("done", {})
                await sock.close(1000, "Done")
            else:
                await self._follow(sock, thread_id)
        except ConnectionError:
            pass
        finally:
            if cached is None:
                self.limits.close_live(ip)
        return sock.ws if sock is not None else web.Response(status=400)

    async def _follow(self, sock: LiveSocket, thread_id: str) -> None:
        watcher = self.hub.watcher(thread_id)
        q, view = await watcher.subscribe()
        try:
            if view is None or not view.found:
                await sock.send("gone", {})
                await sock.close(1000, "Gone")
                return
            await sock.send(*state_event(view))
            if not view.following:
                self.renders.put(thread_id, view)
                await sock.send("done", {})
                await sock.close(1000, "Done")
                return
            if not await sock.pump(q):
                return
            # Finished, or this viewer fell behind and reconnects for a fresh state.
            final = watcher.view
            if watcher.done and final is not None and not final.following:
                self.renders.put(thread_id, final)
            await sock.close(*self._ended(watcher))
        finally:
            watcher.unsubscribe(q)

    # Live sockets

    async def _check_live(self, request: web.Request, found: bool) -> web.StreamResponse | None:
        """Turns away a live request from another site's page, for something that
        isn't there, or that isn't a WebSocket upgrade.

        Args:
            request: The request.
            found: Whether the page it's for exists.

        Returns:
            The response that turns it away, or None to go on.
        """
        upgrade = wants_websocket(request)
        if upgrade and not origin_allowed(request, self.site_host):
            logger.info("Refused a live connection from origin %r", request.headers.get("Origin"))
            return web.Response(status=403, text="Forbidden")
        if not found:
            return await refuse(request, 404, "Not found")
        if not upgrade:
            return web.Response(status=426, text="This is a WebSocket", headers={"Upgrade": "websocket"})
        return None

    async def _too_many(self, request: web.Request) -> web.StreamResponse:
        return await refuse(request, 429, "Too many live connections", {"Retry-After": "30"})

    async def _open_socket(self, request: web.Request) -> LiveSocket:
        ws = new_socket(self.close_timeout_s)
        __ = await ws.prepare(request)
        return LiveSocket(ws, ping_s=self.keepalive_s, timeout_s=self.pong_timeout_s)

    @staticmethod
    def _ended(watcher: Any) -> tuple[int, str]:
        """How to close a viewer whose queue ended: done, or reconnect for a fresh state
        (it fell behind, or the watcher failed)."""
        return (1000, "Done") if watcher.done and watcher.view is not None and not watcher.view.following \
            else (RESYNC, "Reconnect")


def _query_int(value: str | None) -> int | None:
    """A whole number from the query string, or None."""
    if value is None or not value.isascii() or not value.isdigit() or len(value) > 18:
        return None
    return int(value)


def _graph_range(value: Any) -> int | None:
    """A graph range a viewer asked for, if it's one of the page's."""
    try:
        range_s = int(value)
    except (TypeError, ValueError):
        return None
    return range_s if range_s == DEFAULT_RANGE or range_s in HISTORY_RANGES else None


_ITEM_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,78}[a-z0-9])?$")
_DIFF_SPAN_RE = re.compile(r"^([1-9][0-9]{0,8})\.\.([1-9][0-9]{0,8})$")


def _redirect(location: str) -> web.Response:
    return web.Response(status=302, headers={"Location": location})


def _revision_row(old: PublishedDocument | None, new: PublishedDocument) -> RevisionRow:
    """A history page row: what `new` changed since `old` (the revision before it, or None)."""
    if old is None:
        return RevisionRow(revision=new.revision, updated_at=new.updated_at)
    added = removed = 0
    for line in diff_lines(PublishedDocument(id=old.id, title="", markdown=old.markdown),
                           PublishedDocument(id=new.id, title="", markdown=new.markdown)):
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    old_widgets = {w.id: w for w in old.widgets}
    new_widgets = {w.id: w for w in new.widgets}
    widgets_changed = sum(1 for wid in old_widgets.keys() | new_widgets.keys()
                          if old_widgets.get(wid) != new_widgets.get(wid))
    old_anchors = section_anchors(old.markdown)
    sections = tuple(s.title for s in document_sections(new.markdown) if s.anchor not in old_anchors)
    return RevisionRow(revision=new.revision, updated_at=new.updated_at, added=added, removed=removed,
                       widgets_changed=widgets_changed, sections=sections)


def _doc_headers(etag: str, csp: str, cache: str = "no-cache") -> dict[str, str]:
    """A document response's headers.

    A document keeps its URL across `!ask` edits, so its page and raw Markdown
    use `no-store`: Cloudflare's Browser Cache TTL turns `no-cache` into
    `max-age=14400`, and the browser then kept the old version for 4 hours.
    Widget frames keep `no-cache`, since their URLs carry the revision, and add
    `no-transform` so Cloudflare leaves them alone: its JavaScript Detections
    script, injected into a sandboxed frame, only fails and shows as an error.
    """
    return {"ETag": etag, "Cache-Control": cache, "Content-Security-Policy": csp}
