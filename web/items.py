"""The item reference: `/items` and `/items/<slug>`.

The bot saves every item's definition and credit price as `items.json`
(`bot/itemref.py`). The site serves that file, gzipped, at
`/items/data.json?v=<version>` (the version is a hash of its content, so it's
cached for a day), and `static/items.js` builds the page from it: category
tabs, the list and the Armor/Weapons tier grid, search and filters, and each
item's panel. `/items/<slug>` is the same page with that item's panel open; the
server puts the item's name and description in it, so the link works before
the script loads.
"""

from __future__ import annotations

import gzip
import hashlib
import html
import json
import os
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bot.itemref import SCHEMA_VERSION
from web.pages import page as _page

# Bump when the page's HTML changes.
ITEMS_RENDER_VERSION = 1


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


def _config(loaded: LoadedItems, towns: Iterable[str], slug: str | None, events: str | None,
            lookup: bool) -> str:
    data = {"data": f"/items/data.json?v={loaded.version}", "towns": sorted(towns), "item": slug,
            "events": events, "lookup": lookup}
    # Inside <script>, only "</" could end it early.
    return json.dumps(data, separators=(",", ":")).replace("</", "<\\/")


def items_page(loaded: LoadedItems, *, towns: Iterable[str] = (), slug: str | None = None,
               events: str | None = None, lookup: bool = False) -> str:
    """The whole page, with the item `slug`'s panel open if given (it must be in `loaded`).

    Args:
        loaded: The item file.
        towns: The bot's towns, for the stock links.
        slug: The item whose panel starts open.
        events: The live socket's path, or None when there's no stock to show.
        lookup: Whether the socket answers viewer lookups.
    """
    info = loaded.items.get(slug) if slug else None
    title = f"{info.name} · Item reference" if info else "Item reference"
    drawer = ""
    if info:
        drawer = (f'<h2>{_esc(info.name)}</h2><div><span class="ichip">{_esc(info.category)}</span></div>'
                  + (f'<div class="desc">{_esc(info.description)}</div>' if info.description else ""))
    body = f"""    <main class="it-main">
        <h1>Item reference</h1>
        <div class="viewer" id="viewer" hidden></div>
        <div class="towns" id="towns" hidden></div>
        <div class="controls">
            <label>search <input type="text" id="q" placeholder="name or stat, e.g. crit" autocomplete="off" spellcheck="false"></label>
            <label id="instock-l" class="off"><input type="checkbox" id="instock" disabled> in stock only</label>
            <label><input type="checkbox" id="redeem"> redeemable only</label>
            <label id="equip-l" class="off" title="choose a character first"><input type="checkbox" id="equip-only" disabled> can equip</label>
            <label title="quest items, loot boxes and the like"><input type="checkbox" id="other"> other items</label>
            <span class="seg" role="group" aria-label="view"><button type="button" id="v-list" aria-pressed="true">list</button><button type="button" id="v-grid" aria-pressed="false" disabled>tier grid</button></span>
        </div>
        <div class="tabs" id="tabs" role="tablist"></div>
        <div id="view"><p class="empty">Loading items…</p></div>
    </main>
    <aside class="it-drawer{" open" if info else ""}" id="drawer" aria-hidden="{"false" if info else "true"}">{drawer}</aside>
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
