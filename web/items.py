"""The item reference: `/items` and `/items/<slug>`.

The bot saves every item's definition and credit price as `items.json`
(`bot/itemref.py`). The site serves that file, gzipped, at
`/items/data.json?v=<version>` (the version is a hash of its content, so it's
cached for a day), and `static/items.js` builds the page from it: category
tabs, the list, the picture grid and the Armor/Weapons tiers, search and filters, and each
item's window, over the list. The pictures are the bot's
(`bot/itempictures.py`), at `/items/img/`. `/items/<slug>` is the same page
with that item's window open; the server puts the item's name and description
in it, so the link works before the script loads.

Each town's stock comes over the page's WebSocket (`/items/events`): `StockHub`
demands the bot's `stock` topic (`bot/stockfeed.py`) while any viewer is
connected, and sends each viewer every town's latest counts, then each town
again whenever the bot publishes it. A town's last counts are kept while the
bot is away. Viewers never cause more than the bot's one read every 45 s.
"""

from __future__ import annotations

import gzip
import hashlib
import html
import asyncio
import json
import os
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from bot.itemref import SCHEMA_VERSION
from web.livesocket import Outgoing, encode
from web.pages import page as _page
from web.push import PushStore

# Bump when the page's HTML changes.
ITEMS_RENDER_VERSION = 11
STOCK_TOPIC = "stock"
STOCK_DEMAND_KEY = "all"
# A viewer's queue: every town's stock fits, with room for lookups.
QUEUE_SIZE = 64


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


@dataclass(frozen=True)
class ItemInfo:
    """What the server needs of one item for its page."""

    name: str
    category: str
    description: str = ""


@dataclass(frozen=True)
class LoadedItems:
    """The item file as served.

    Attributes:
        stamp: The file's `(st_mtime_ns, st_size)`.
        version: A hash of its content, for the data URL.
        body: The JSON.
        gzipped: The JSON, gzipped.
        items: Each item by slug.
    """

    stamp: tuple[int, int]
    version: str
    body: bytes
    gzipped: bytes
    items: dict[str, ItemInfo] = field(default_factory=dict)


class ItemReference:
    """The bot's `items.json`, read again when it changes."""

    def __init__(self, path: str | os.PathLike[str] | None):
        self.path = Path(path) if path else None
        self._loaded: LoadedItems | None = None
        self._lock = threading.Lock()

    def load(self) -> LoadedItems | None:
        """The current file (blocking; call it in a thread), or None when there's none."""
        if self.path is None:
            return None
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        stamp = (st.st_mtime_ns, st.st_size)
        with self._lock:
            if self._loaded is not None and self._loaded.stamp == stamp:
                return self._loaded
            try:
                body = self.path.read_bytes()
                data = json.loads(body)
            except (OSError, ValueError):
                return self._loaded
            if not isinstance(data, dict) or data.get("v") != SCHEMA_VERSION or not isinstance(data.get("I"), list):
                return None
            cats = data.get("C") or []
            items: dict[str, ItemInfo] = {}
            for o in data["I"]:
                if isinstance(o, dict) and o.get("u") and o.get("n"):
                    c = o.get("c")
                    items[str(o["u"])] = ItemInfo(
                        name=str(o["n"]), category=str(cats[c]) if isinstance(c, int) and c < len(cats) else "",
                        description=str(o.get("d") or ""))
            version = hashlib.sha256(body).hexdigest()[:16]
            self._loaded = LoadedItems(stamp, version, body, gzip.compress(body, 9), items)
            return self._loaded


class StockHub:
    """The `/items` viewers, and each town's stock as last sent to them.

    Args:
        store: The push store the bot's snapshots land in.
        set_demand: Tells the bot whether anyone is watching (`PushListener.set_demand`).
    """

    def __init__(self, store: PushStore, set_demand: Callable[[str, set[str]], None] | None = None):
        self.store = store
        self.set_demand = set_demand
        self.viewers: set[asyncio.Queue[Outgoing | None]] = set()
        # town -> (the bot's payload, as sent): kept while the bot is away
        self._latest: dict[str, dict[str, Any]] = {}
        self._unsubscribe: Callable[[], None] | None = None

    def start(self) -> None:
        self._unsubscribe = self.store.subscribe(self._on_push)

    def stop(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        for q in self.viewers:
            offer(q, None)

    def subscribe(self) -> asyncio.Queue[Outgoing | None]:
        """A new viewer's queue, with every town's stock already in it."""
        self._refresh()
        q: asyncio.Queue[Outgoing | None] = asyncio.Queue(QUEUE_SIZE)
        for town in sorted(self._latest):
            offer(q, stock_frame(self._latest[town]))
        self.viewers.add(q)
        if len(self.viewers) == 1 and self.set_demand is not None:
            self.set_demand(STOCK_TOPIC, {STOCK_DEMAND_KEY})
        return q

    def unsubscribe(self, q: asyncio.Queue[Outgoing | None]) -> None:
        self.viewers.discard(q)
        if not self.viewers and self.set_demand is not None:
            self.set_demand(STOCK_TOPIC, set())

    def stock(self, town: str) -> dict[str, Any] | None:
        self._refresh()
        return self._latest.get(town)

    def _refresh(self) -> list[str]:
        """Takes the store's newer payloads; returns the towns that changed."""
        changed = []
        for town in self.store.keys(STOCK_TOPIC):
            payload = self.store.get(STOCK_TOPIC, town)
            if isinstance(payload, dict) and isinstance(payload.get("items"), dict) \
                    and payload is not self._latest.get(town):
                self._latest[town] = payload
                changed.append(town)
        return changed

    def _on_push(self, topic: str) -> None:
        if topic not in (STOCK_TOPIC, "*"):
            return
        for town in self._refresh():
            frame = stock_frame(self._latest[town])
            for q in list(self.viewers):
                offer(q, frame)


def stock_frame(payload: dict[str, Any]) -> str:
    """A town's `stock` message: its counts, coins, and how old they are in seconds."""
    at = payload.get("at")
    age = max(0.0, time.time() - at) if isinstance(at, (int, float)) else 0.0
    data = {"town": str(payload.get("town") or ""), "items": payload.get("items") or {},
            "coins": payload.get("coins"), "age": round(age, 1)}
    if payload.get("partial"):
        data["partial"] = True  # some of its characters aren't counted yet
    return encode("stock", data)


def offer(q: asyncio.Queue[Outgoing | None], event: Outgoing | None) -> None:
    """Queues `event`, dropping the oldest when the viewer is far behind."""
    while True:
        try:
            q.put_nowait(event)
            return
        except asyncio.QueueFull:
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass


def _config(loaded: LoadedItems, towns: Iterable[str], slug: str | None, events: str | None,
            lookup: bool) -> str:
    data = {"data": f"/items/data.json?v={loaded.version}", "towns": sorted(towns), "item": slug,
            "events": events, "lookup": lookup}
    # Inside <script>, only "</" could end it early.
    return json.dumps(data, separators=(",", ":")).replace("</", "<\\/")


def items_page(loaded: LoadedItems, *, towns: Iterable[str] = (), slug: str | None = None,
               events: str | None = None, lookup: bool = False) -> str:
    """The whole page, with the item `slug`'s window open if given (it must be in `loaded`).

    Args:
        loaded: The item file.
        towns: The bot's towns, for the stock links.
        slug: The item whose window starts open.
        events: The live socket's path, or None when there's no stock to show.
        lookup: Whether the socket answers viewer lookups.
    """
    info = loaded.items.get(slug) if slug else None
    title = f"{info.name} · Item reference" if info else "Item reference"
    chips = f'<span class="ichip">{_esc(info.category)}</span>' if info else ""
    item = f'<div class="desc">{_esc(info.description)}</div>' if info and info.description else ""
    body = f"""    <main class="it-main">
        <h1>Item reference</h1>
        <div class="viewer" id="viewer" hidden></div>
        <div class="towns" id="towns" hidden></div>
        <div class="controls">
            <label>search <input type="text" id="q" placeholder="name or stat, e.g. crit" autocomplete="off" spellcheck="false"></label>
            <label id="instock-l" class="off"><input type="checkbox" id="instock" disabled> in stock only</label>
            <label><input type="checkbox" id="redeem"> redeemable only</label>
            <label id="equip-l" class="off" title="choose a character first"><input type="checkbox" id="equip-only" disabled> can equip</label>
            <label title="leftovers of old versions and the like"><input type="checkbox" id="other"> other items</label>
        </div>
        <div class="controls view-row">
            <span class="view-label">view</span>
            <span class="seg" role="group" aria-label="view"><button type="button" id="v-list" aria-pressed="false">list</button><button type="button" id="v-grid" aria-pressed="true">grid</button><button type="button" id="v-tiers" aria-pressed="false" disabled>tiers</button></span>
            <span class="sort" id="sort" hidden></span>
        </div>
        <div class="tabs" id="tabs" role="tablist"></div>
        <div class="sets" id="sets" role="group" aria-label="gear set" hidden></div>
        <div id="view"><p class="empty">Loading items…</p></div>
    </main>
    <div class="it-dialog" id="item" role="dialog" aria-labelledby="item-name" aria-modal="true"{"" if info else " hidden"}>
        <div class="it-head"><div id="item-pic"></div><div class="it-title"><h2 id="item-name">{_esc(info.name) if info else ""}</h2><div id="item-chips">{chips}</div></div><a class="close" id="close" href="/items" aria-label="close">✕</a></div>
        <div class="it-body" id="item-body" tabindex="-1"{" autofocus" if info else ""}><div id="item-main">{item}</div><div id="item-uses"></div></div>
    </div>
    <div class="it-backdrop" id="backdrop"></div>
    <div class="it-card" id="card" role="tooltip" hidden></div>
    <div class="toast" id="toast" role="status"></div>
    <script type="application/json" id="it-data">{_config(loaded, towns, slug if info else None, events, lookup)}</script>"""
    top_left = '<span class="item-title">Item reference</span>'
    top_right = '<span class="info live-badge" id="it-badge" data-state="unknown" hidden></span>'
    return _page(title, body, top_left=top_left, top_right=top_right,
                 scripts=("socket.js", "items.js"), styles=("items.css",))


def items_missing_page() -> str:
    body = """    <main class="simple-page">
        <h1>Item reference</h1>
        <p>The item list isn't available yet. Try again in a minute.</p>
    </main>"""
    return _page("Item reference", body, top_left='<span class="item-title">Item reference</span>',
                 top_right='<a href="/" class="button">[home]</a>')


def item_not_found_page() -> str:
    body = """    <main class="simple-page">
        <h1>Item not found</h1>
        <p>No item has that name. <a href="/items">See every item.</a></p>
    </main>"""
    return _page("Item not found", body, top_left="<span>404</span>",
                 top_right='<a href="/items" class="button">[items]</a>')


def data_response_parts(loaded: LoadedItems, accept_encoding: str) -> tuple[bytes, dict[str, Any]]:
    """The data file's body and headers, gzipped when the client takes it."""
    headers: dict[str, Any] = {"Vary": "Accept-Encoding"}
    if "gzip" in (accept_encoding or "").lower():
        headers["Content-Encoding"] = "gzip"
        return loaded.gzipped, headers
    return loaded.body, headers
