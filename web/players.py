"""The live player list of a town at `/p/<town>`: `!playerlist` on the site.

The bot publishes each watched town's players on the `players` push topic
(`bot/playerfeed.py`) and the towns it runs on `players.towns`. `PlayerHub`
keeps the viewers of each town, tells the bot through the push listener which
towns are watched (`demand`), and sends each new payload to the viewers over
a WebSocket (`web/livesocket.py`). The bot polls a town at most every 15 s however many viewers it has, so
viewers can't add game queries.

Each payload has the last 10 minutes of each player's graphs. A viewer who
picks a longer graph range (`?range=<seconds>` when it connects, or a
`{"type": "range"}` message on the open socket) is counted
under `<town>@<seconds>` on the `players.history` topic; the bot fetches
each demanded range from Prometheus every minute or few
(`playerlist.history_refresh`) and the hub sends it as a `history` event.

The page is rendered here with the bot's default columns sorted by name, so it
reads without JavaScript. `static/players.js` then does the sorting, filters,
grouping, column choice, pins (kept in the viewer's browser only) and the live
updates.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
from pathlib import Path
from datetime import UTC, datetime
from typing import Any, Callable

from web.playerdelta import history_delta, payload_delta
from web.push import PushStore

TOPIC = "players"
TOWNS_TOPIC = "players.towns"
HISTORY_TOPIC = "players.history"
# The graph ranges a viewer can pick, in seconds (`playerlist.GRAPH_RANGES`).
# The first comes in every payload; the others are history.
DEFAULT_RANGE = 600
HISTORY_RANGES = (1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 24 * 3600)
TOWN_RE = re.compile(r"^[a-z0-9_]{1,25}$")
QUEUE_SIZE = 4
# Bump when the HTML output changes.
PLAYERS_RENDER_VERSION = 3
STATIC_DIR = Path(__file__).parent / "static"


def _static_version(*names: str) -> str:
    """A hash of the page's own static files, for their URLs: a browser can't keep
    an old players.js that reads the payload another way."""
    digest = hashlib.sha256()
    for name in names:
        try:
            digest.update((STATIC_DIR / name).read_bytes())
        except OSError:
            pass
    return digest.hexdigest()[:12]


STATIC_VERSION = _static_version("socket.js", "players.js", "players.css")

Event = tuple[str, dict[str, Any]]


def payload_age(payload: dict[str, Any] | None, now: datetime | None = None) -> float | None:
    """Seconds since the bot built the payload (same computer, same clock), or None."""
    if not isinstance(payload, dict) or not payload.get("at"):
        return None
    try:
        at = datetime.fromisoformat(str(payload["at"]))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return max(0.0, ((now or datetime.now(UTC)) - at).total_seconds())


class PlayerHub:
    """The viewers of each town's page, and the latest payload of each town.

    Args:
        store: The push store the bot's snapshots land in.
        set_demand: Tells the bot which towns are watched (`PushListener.set_demand`).
    """

    def __init__(self, store: PushStore, set_demand: Callable[[str, set[str]], None] | None = None):
        self.store = store
        self.set_demand = set_demand
        self.viewers: dict[str, set[asyncio.Queue[Event | None]]] = {}
        # Each viewer's graph range, when it isn't DEFAULT_RANGE.
        self.ranges: dict[asyncio.Queue[Event | None], int] = {}
        self._history_demand: set[str] = set()
        # `<town>@<seconds>` -> the history last sent to its viewers, and its number
        self._latest_history: dict[str, Any] = {}
        self._history_seq: dict[str, int] = {}
        self._towns: frozenset[str] | None = None
        # town -> the payload last sent to its viewers (kept while the bot is away),
        # and its number: a delta goes from one number to the next
        self._latest: dict[str, dict[str, Any]] = {}
        self._seq: dict[str, int] = {}
        self._next_seq = 1
        self._live = store.live
        self._unsubscribe: Callable[[], None] | None = None

    def start(self) -> None:
        self._unsubscribe = self.store.subscribe(self._on_push)

    def stop(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
        for queues in self.viewers.values():
            for q in queues:
                _offer(q, None)

    def towns(self) -> frozenset[str] | None:
        """The bot's towns, as it last said; None until it has said."""
        towns = self.store.get(TOWNS_TOPIC, "all")
        if isinstance(towns, list):
            self._towns = frozenset(str(t).lower() for t in towns)
        return self._towns

    def known(self, town: str) -> bool:
        """Whether `town` is one of the bot's. Before the bot has said, any well-formed name is let through."""
        if not TOWN_RE.match(town):
            return False
        towns = self.towns()
        return towns is None or town in towns

    def payload(self, town: str) -> dict[str, Any] | None:
        self._advance(town)
        return self._latest.get(town)

    def _number(self) -> int:
        seq = self._next_seq
        self._next_seq += 1
        return seq

    def _advance(self, town: str) -> bool:
        """Takes the bot's newest payload for `town`, sending its viewers a delta
        (or the whole payload when a delta can't be made). True if it changed."""
        current = self.store.get(TOPIC, town)
        before = self._latest.get(town)
        if not isinstance(current, dict) or current is before:
            return False
        base = self._seq.get(town)
        seq = self._number()
        self._latest[town] = current
        self._seq[town] = seq
        queues = self.viewers.get(town)
        if queues:
            delta = payload_delta(before, current) if base is not None else None
            if delta is not None:
                event: Event = ("delta", {"payload": delta, "age": payload_age(current), "seq": seq, "base": base})
            else:
                event = ("snapshot", {"payload": current, "age": payload_age(current), "seq": seq})
            for q in queues:
                _offer(q, event)
        return True

    def state(self, town: str) -> dict[str, Any]:
        """The page's status: `live`, `offline` (with `reason`), `waiting` (no data yet) or `disconnected`."""
        payload = self.payload(town)
        if not self.store.live:
            return {"state": "disconnected", "reason": "The bot isn't connected."}
        if payload is None:
            return {"state": "waiting", "reason": ""}
        if payload.get("status") == "offline":
            return {"state": "offline", "reason": str(payload.get("reason") or "")}
        return {"state": "live", "reason": ""}

    def snapshot_event(self, town: str) -> Event | None:
        """The whole payload, for a new viewer; deltas follow from its `seq`."""
        payload = self.payload(town)
        if payload is None:
            return None
        return "snapshot", {"payload": payload, "age": payload_age(payload), "seq": self._seq.get(town)}

    def history_event(self, town: str, range_s: int) -> Event | None:
        """The town's whole graphs over `range_s` (a HISTORY_RANGES one), once the bot has sent them."""
        key = f"{town}@{range_s}"
        self._advance_history(key)
        payload = self._latest_history.get(key)
        if payload is None:
            current = self.store.get(HISTORY_TOPIC, key)
            payload = current if isinstance(current, dict) else None
        if payload is None:
            return None
        return "history", {"payload": payload, "seq": self._history_seq.get(key)}

    def _advance_history(self, key: str) -> None:
        """Takes the bot's newest history for `key`, sending its viewers a delta
        (or the whole history)."""
        current = self.store.get(HISTORY_TOPIC, key)
        before = self._latest_history.get(key)
        if not isinstance(current, dict) or current is before:
            return
        base = self._history_seq.get(key)
        seq = self._number()
        self._latest_history[key] = current
        self._history_seq[key] = seq
        town, _, range_text = key.partition("@")
        range_s = int(range_text) if range_text.isdigit() else 0
        queues = [q for q in self.viewers.get(town, ()) if self.ranges.get(q) == range_s]
        if not queues:
            return
        delta = history_delta(before, current) if base is not None else None
        if delta is not None:
            event: Event = ("history_delta", {"payload": delta, "seq": seq, "base": base})
        else:
            event = ("history", {"payload": current, "seq": seq})
        for q in queues:
            _offer(q, event)

    def subscribe(self, town: str, range_s: int = DEFAULT_RANGE) -> asyncio.Queue[Event | None]:
        q: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=QUEUE_SIZE)
        # Take in what the bot sent before adding the viewer: the viewer gets it
        # whole from `snapshot_event` and `history_event`, not queued as well.
        self._advance(town)
        if range_s in HISTORY_RANGES:
            self._advance_history(f"{town}@{range_s}")
        first = town not in self.viewers
        self.viewers.setdefault(town, set()).add(q)
        if range_s in HISTORY_RANGES:
            self.ranges[q] = range_s
        if first:
            self._demand_changed()
        self._history_demand_changed()
        return q

    def set_range(self, town: str, q: asyncio.Queue[Event | None], range_s: int) -> Event | None:
        """Moves a viewer to another graph range, over its open connection.

        Args:
            town: The viewer's town.
            q: The viewer's queue, from `subscribe`.
            range_s: `DEFAULT_RANGE` (the payload's own graphs) or one of `HISTORY_RANGES`.

        Returns:
            The range's whole history to send the viewer now, or None when
            it's the default range or the bot hasn't sent that range yet (it
            comes as a `history` event once it does).
        """
        if q not in self.viewers.get(town, ()):
            return None
        if range_s in HISTORY_RANGES:
            # Take in what the bot sent before moving the viewer: it gets it whole below.
            self._advance_history(f"{town}@{range_s}")
            self.ranges[q] = range_s
        else:
            __ = self.ranges.pop(q, None)
        self._history_demand_changed()
        return self.history_event(town, range_s) if range_s in HISTORY_RANGES else None

    def unsubscribe(self, town: str, q: asyncio.Queue[Event | None]) -> None:
        queues = self.viewers.get(town)
        if queues is None:
            return
        queues.discard(q)
        self.ranges.pop(q, None)
        if not queues:
            del self.viewers[town]
            self._demand_changed()
        self._history_demand_changed()

    def _demand_changed(self) -> None:
        if self.set_demand is not None:
            self.set_demand(TOPIC, set(self.viewers))

    def _history_keys(self) -> set[str]:
        return {
            f"{town}@{self.ranges[q]}"
            for town, queues in self.viewers.items() for q in queues if q in self.ranges
        }

    def _history_demand_changed(self) -> None:
        keys = self._history_keys()
        if keys == self._history_demand:
            return
        self._history_demand = keys
        for key in list(self._latest_history):
            if key not in keys:
                del self._latest_history[key]
                self._history_seq.pop(key, None)
        if self.set_demand is not None:
            self.set_demand(HISTORY_TOPIC, set(keys))

    def _on_history(self) -> None:
        for key in list(self._history_demand):
            self._advance_history(key)

    def _on_push(self, topic: str) -> None:
        if topic in (HISTORY_TOPIC, "*"):
            self._on_history()
        if topic not in (TOPIC, TOWNS_TOPIC, "*"):
            return
        live_changed = self.store.live != self._live
        self._live = self.store.live
        for town, queues in self.viewers.items():
            changed = self._advance(town)
            if live_changed or changed:
                status = ("status", self.state(town))
                for q in queues:
                    _offer(q, status)


def _offer(q: asyncio.Queue[Event | None], event: Event | None) -> None:
    """Queues `event`, dropping the oldest when the viewer is behind: only the latest state matters."""
    while True:
        try:
            q.put_nowait(event)
            return
        except asyncio.QueueFull:
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass


# The page


def _esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


def _json_script(data: Any) -> str:
    """JSON that is safe inside a `<script type="application/json">`."""
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _head(title: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">

<head>
    <meta charset="UTF-8">
    <meta name="referrer" content="no-referrer">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="color-scheme" content="dark light">
    <title>{_esc(title)}</title>
    <link rel="icon" href="/favicon.ico">
    <link rel="stylesheet" href="/static/theme.css">
    <link rel="stylesheet" href="/static/site.css">
    <link rel="stylesheet" href="/static/players.css?v={STATIC_VERSION}">
    <script src="/static/socket.js?v={STATIC_VERSION}" defer></script>
    <script src="/static/players.js?v={STATIC_VERSION}" defer></script>
</head>
"""


def _header_lines(payload: dict[str, Any]) -> str:
    header = payload.get("header") or {}
    lines = []
    if header.get("multiplier"):
        lines.append(("Global multiplier", header["multiplier"]))
    if header.get("boosts"):
        lines.append(("Boosts", header["boosts"]))
    if header.get("event"):
        lines.append(("Current event", header["event"]))
    if header.get("tower"):
        lines.append(("Tower", header["tower"]))
    return "".join(f'<div><span class="muted">{_esc(k)}:</span> {_esc(v)}</div>' for k, v in lines)


def _table(payload: dict[str, Any]) -> str:
    """The table with the default columns, sorted by name (the payload's order)."""
    columns = [c for c in payload.get("columns") or [] if c.get("default")]
    head = '<th class="pl-a" title="x: not earning EXP, *: should sail, -: skill maxed">A</th>' + "".join(
        f'<th class="{"pl-r" if c.get("right") else ""}{" pl-name" if c["id"] == "name" else ""}"'
        f' title="{_esc(c.get("title") or c.get("label", ""))}">{_esc(c.get("label", ""))}</th>'
        for c in columns
    )
    rows = []
    for row in payload.get("rows") or []:
        cells = row.get("cells") or {}
        tds = "".join(
            f'<td class="{"pl-r" if c.get("right") else ""}{" pl-name" if c["id"] == "name" else ""}">'
            f'{_esc(cells.get(c["id"], ""))}</td>'
            for c in columns
        )
        notes = row.get("notes") or ""
        title = f' title="{_esc(notes)}"' if notes else ""
        rows.append(f'<tr><td class="pl-a"{title}>{_esc(row.get("action") or "")}</td>{tds}</tr>')
    return (f'<table class="pl-table" id="pl-table"><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>')


_STATE_LABELS = {
    "live": "[live]",
    "offline": "[offline]",
    "waiting": "[waiting]",
    "disconnected": "[bot offline]",
}


def _status_text(state: dict[str, Any], payload: dict[str, Any] | None) -> str:
    at = (payload or {}).get("at")
    stamp = ""
    if at:
        try:
            stamp = datetime.fromisoformat(str(at)).strftime("%d %b %Y %H:%M:%S UTC")
        except ValueError:
            stamp = ""
    parts = [state.get("reason") or ""]
    if stamp:
        parts.append(f"As of {stamp}.")
    elif state["state"] == "waiting":
        parts.append("Getting the town's players…")
    return " ".join(p for p in parts if p)


def players_page(town: str, payload: dict[str, Any] | None, state: dict[str, Any]) -> str:
    """The whole `/p/<town>` page."""
    title = f"Players in {town}"
    has_rows = bool(payload and payload.get("columns"))
    body = _table(payload) if has_rows else ""
    header = _header_lines(payload) if payload else ""
    count = len((payload or {}).get("rows") or [])
    count_text = f"{count} {'player' if count == 1 else 'players'} total" if has_rows else ""
    data = _json_script({"payload": payload, "age": payload_age(payload), "state": state})
    return f"""{_head(title)}
<body class="players-page">
    <div class="top-bar-hover">
        <div class="top-bar single-line">
            <div class="left item-title-wrap"><span class="item-title">{_esc(title)}</span></div>
            <div class="right">
                <span class="info live-badge" id="pl-badge" data-state="{_esc(state['state'])}">{_esc(_STATE_LABELS.get(state['state'], ''))}</span>
                <button type="button" class="button" id="pl-pause" hidden>[pause]</button>
                <button type="button" class="button" id="pl-link" hidden>[copy url]</button>
            </div>
        </div>
    </div>
    <main class="pl-main" id="pl" data-town="{_esc(town)}" data-events="/p/{_esc(town)}/events">
        <h1>{_esc(title)}</h1>
        <div class="pl-head" id="pl-head">{header}</div>
        <p class="live-status" id="pl-status" data-state="{_esc(state['state'])}">{_esc(_status_text(state, payload))}</p>
        <div class="pl-controls" id="pl-controls" hidden></div>
        <div class="pl-table-wrap" id="pl-wrap">{body}</div>
        <p class="muted" id="pl-empty" hidden>No players match.</p>
        <p class="muted" id="pl-count">{_esc(count_text)}</p>
    </main>
    <script type="application/json" id="pl-data">{data}</script>
</body>

</html>
"""


def players_not_found_page() -> str:
    return f"""{_head("Town not found")}
<body>
    <div class="top-bar-hover">
        <div class="top-bar single-line">
            <div class="left item-title-wrap"><span>404</span></div>
            <div class="right"><a href="/" class="button">[home]</a></div>
        </div>
    </div>
    <main class="simple-page">
        <h1>No such town</h1>
        <p>The bot doesn't run a town by that name.</p>
    </main>
</body>

</html>
"""
