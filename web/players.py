"""The live player list of a town at `/p/<town>`: `!playerlist` on the site.

The bot publishes each watched town's players on the `players` push topic
(`bot/playerfeed.py`) and the towns it runs on `players.towns`. `PlayerHub`
keeps the viewers of each town, tells the bot through the push listener which
towns are watched (`demand`), and sends each new payload to the viewers over
a WebSocket (`web/livesocket.py`): a `status` on connect and whenever it
changes, the whole payload, then deltas (`web/playerdelta.py`). The bot polls
a town at most every 10 s however many viewers it has, so viewers can't add
game queries.

Each payload has the last 10 minutes of each player's graphs and the town's.
A viewer who picks a longer graph range (`?range=<seconds>` when it connects,
or a `{"type": "range"}` message on the open socket) is counted under
`<town>@<seconds>` on the `players.history` topic; the bot fetches each
demanded range from Prometheus every minute or few
(`playerlist.history_refresh`) and the hub sends it as a `history` event.
The town's graphs have a range of their own (`?town_range=`, or a range
message with `"graphs": "town"`): a history goes to a viewer with only the
parts its ranges use (the players' rows, the town's graphs or both).

Payloads and histories are numbered. A reconnecting page passes back the
numbers it has (`?seq=`, and `?range_seq=` and `?town_range_seq=` for its
ranges' histories) and is sent only what's newer: nothing when it has the
latest, a delta when it has the one before, else the whole of it.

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
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from web.livesocket import Outgoing, encode
from web.playerdelta import (
    LATEST_PROTOCOL,
    SLIM_PROTOCOL,
    history_delta,
    legacy_history_delta,
    legacy_payload_delta,
    payload_delta,
    ws_history,
    ws_snapshot,
    wire_format,
)
from web.push import PushStore

TOPIC = "players"
TOWNS_TOPIC = "players.towns"
HISTORY_TOPIC = "players.history"
# The graph ranges a viewer can pick, in seconds (`playerlist.GRAPH_RANGES`).
# The first comes in every payload; the others are history.
DEFAULT_RANGE = 600
HISTORY_RANGES = (1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 24 * 3600)
TOWN_RE = re.compile(r"^[a-z0-9_]{1,25}$")
QUEUE_SIZE = 16
# A history this old (or two of its steps, if longer) shows as loading: see `history_stale`.
STALE_HISTORY_S = 120
# How long a range's latest history (and its number) is kept after its last
# viewer leaves, so a page that comes back with it (a reconnect, a tab shown
# again) isn't sent it again. The push store has the same history until the
# bot sends the next, so keeping it costs little.
HISTORY_KEEP_S = 600
# Bump when the HTML output changes.
PLAYERS_RENDER_VERSION = 5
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

    What goes to many viewers is encoded once (`web/livesocket.py`'s `encode`)
    and queued as text: one encoding per wire format (`web/playerdelta.py`'s
    `wire_format`: the legacy one, then one per protocol from `SLIM_PROTOCOL` on).
    A whole payload's or history's JSON is kept for the next viewer that needs it.

    Args:
        store: The push store the bot's snapshots land in.
        set_demand: Tells the bot which towns are watched (`PushListener.set_demand`).
    """

    def __init__(self, store: PushStore, set_demand: Callable[[str, set[str]], None] | None = None):
        self.store = store
        self.set_demand = set_demand
        self.viewers: dict[str, set[asyncio.Queue[Outgoing | None]]] = {}
        # Each viewer's graph range and its town graphs' range, when they aren't
        # DEFAULT_RANGE, and its page's protocol.
        self.ranges: dict[asyncio.Queue[Outgoing | None], int] = {}
        self.town_ranges: dict[asyncio.Queue[Outgoing | None], int] = {}
        self.protos: dict[asyncio.Queue[Outgoing | None], int] = {}
        self._history_demand: set[str] = set()
        # `<town>@<seconds>` -> the history last sent to its viewers, and its number
        self._latest_history: dict[str, Any] = {}
        self._history_seq: dict[str, int] = {}
        # `<town>@<seconds>` -> the number and history before the latest, while
        # watched: a page one behind gets a delta
        self._previous_history: dict[str, tuple[int, Any]] = {}
        # `<town>@<seconds>` -> (wire format, parts) -> the latest history as a
        # delta from the previous (None: only the whole will do), as sent
        self._history_deltas: dict[str, dict[tuple[int, Parts], str | None]] = {}
        # `<town>@<seconds>` nobody watches now -> when its last viewer left
        self._history_left: dict[str, float] = {}
        self.clock: Callable[[], float] = time.monotonic
        self._towns: frozenset[str] | None = None
        self._platforms: dict[str, tuple[str, ...]] = {}
        # town -> the payload last sent to its viewers (kept while the bot is away),
        # and its number: a delta goes from one number to the next
        self._latest: dict[str, dict[str, Any]] = {}
        self._seq: dict[str, int] = {}
        # town -> the number and payload before the latest: a page one behind gets a delta
        self._previous: dict[str, tuple[int, dict[str, Any]]] = {}
        # town -> the status its viewers were last sent
        self._states: dict[str, dict[str, Any]] = {}
        # (kind, town or history key, wire format) -> (number, JSON of the whole payload or history)
        self._json: dict[tuple[str, str, bool], tuple[int, str]] = {}
        # Numbers go on from the last site's (milliseconds since 1970 when it
        # started), so a page's `?seq=` from before a restart never matches.
        self._next_seq = time.time_ns() // 1_000_000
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

    def platforms(self) -> dict[str, tuple[str, ...]]:
        """Where each town streams ("twitch", "kick"), as the bot last said. Older bots don't say."""
        platforms = self.store.get(TOWNS_TOPIC, "platforms")
        if isinstance(platforms, dict):
            self._platforms = {str(town).lower(): tuple(str(x) for x in names)
                               for town, names in platforms.items() if isinstance(names, list)}
        return self._platforms

    def known(self, town: str) -> bool:
        """Whether `town` is one of the bot's. Before the bot has said, any well-formed name is let through."""
        if not TOWN_RE.match(town):
            return False
        towns = self.towns()
        return towns is None or town in towns

    def payload(self, town: str) -> dict[str, Any] | None:
        self._advance(town)
        return self._latest.get(town)

    def snapshot_seq(self, town: str) -> int | None:
        """The number of the payload `payload(town)` returned last: a page that
        has it passes it back (`?seq=`) and isn't sent it again."""
        return self._seq.get(town)

    def _number(self) -> int:
        seq = self._next_seq
        self._next_seq += 1
        return seq

    def _format(self, q: asyncio.Queue[Outgoing | None]) -> int:
        return wire_format(self.protos.get(q, 1))

    def _whole_json(self, kind: str, name: str, fmt: int, seq: int, build: Callable[[], Any]) -> str:
        """The JSON of a whole payload or history, made once per number and format."""
        hit = self._json.get((kind, name, fmt))
        if hit is not None and hit[0] == seq:
            return hit[1]
        text = _dumps(build())
        self._json[(kind, name, fmt)] = (seq, text)
        return text

    def _forget_json(self, name: str) -> None:
        for key in [k for k in self._json if k[1] == name]:
            del self._json[key]

    def _snapshot_frame(self, town: str, fmt: int) -> str:
        payload = self._latest[town]
        seq = self._seq[town]
        body = self._whole_json("snapshot", town, fmt, seq,
                                lambda: ws_snapshot(payload, fmt) if fmt >= SLIM_PROTOCOL else payload)
        return _frame("snapshot", body, age=payload_age(payload), seq=seq)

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
        if before is not None and base is not None:
            self._previous[town] = (base, before)
        else:
            __ = self._previous.pop(town, None)
        frames: dict[int, str] = {}
        for q in self.viewers.get(town, ()):
            fmt = self._format(q)
            if fmt not in frames:
                frames[fmt] = self._update_frame(town, before, base, fmt)
            _offer(q, frames[fmt])
        return True

    def _update_frame(self, town: str, before: dict[str, Any] | None, base: int | None, fmt: int) -> str:
        """The latest payload for viewers that have `before`, numbered `base`, in wire format `fmt`."""
        current, seq = self._latest[town], self._seq[town]
        delta = None
        if before is not None and base is not None:
            delta = (payload_delta(before, current, fmt) if fmt >= SLIM_PROTOCOL
                     else legacy_payload_delta(before, current))
        if delta is None:
            return self._snapshot_frame(town, fmt)
        return encode("delta", {"payload": delta, "age": payload_age(current), "seq": seq, "base": base})

    def state(self, town: str) -> dict[str, Any]:
        """The page's status: `live`, `offline` (with `reason`), `waiting` (no data yet) or `disconnected`."""
        payload = self.payload(town)
        if not self.store.live:
            return {"state": "disconnected", "reason": "Bot is offline."}
        if payload is None:
            return {"state": "waiting", "reason": ""}
        if payload.get("status") == "offline":
            return {"state": "offline", "reason": str(payload.get("reason") or "")}
        return {"state": "live", "reason": ""}

    def snapshot_frame(self, town: str, have: int | None = None, proto: int = 1) -> str | None:
        """What a new viewer needs of the payload, encoded; deltas follow from its `seq`.

        Args:
            town: The viewer's town.
            have: The number of the payload the page already has (the one
                embedded in it, or its last before a reconnect), if any.
            proto: The page's protocol: `SLIM_PROTOCOL` or later gets the slim
                format, and only those pages pass `have`.

        Returns:
            None when there's no payload yet, or the page has the latest; a
            delta when it has the one before; else the whole payload.
        """
        payload = self.payload(town)
        if payload is None:
            return None
        seq = self._seq[town]
        fmt = wire_format(proto)
        if fmt >= SLIM_PROTOCOL and have is not None:
            if have == seq:
                return None
            previous = self._previous.get(town)
            if previous is not None and previous[0] == have:
                return self._update_frame(town, previous[1], have, fmt)
        return self._snapshot_frame(town, fmt)

    def history_frame(self, town: str, range_s: int, proto: int = 1, parts: Parts = (True, True)) -> str | None:
        """The town's whole graphs over `range_s` (a HISTORY_RANGES one), encoded,
        once the bot has sent them, with only `parts` (see `_parts`).

        A history older than `history_stale` allows (the bot stopped refreshing
        it when nobody watched that range) is marked `stale`: the page shows it
        as loading until the bot's next one, which comes as a delta.
        """
        key = f"{town}@{range_s}"
        self._advance_history(key)
        if key not in self._latest_history:
            return None
        fmt = wire_format(proto)
        return self._history_whole(key, self._history_seq[key], fmt,
                                   parts if fmt >= SLIM_PROTOCOL else (True, False))

    def history_frames(self, town: str, q: asyncio.Queue[Outgoing | None],
                       have: int | None = None, town_have: int | None = None) -> list[str]:
        """What a new viewer needs of each range it watches, for its first messages.

        Args:
            town: The viewer's town.
            q: The viewer's queue, from `subscribe`.
            have: The number of the history the page has for its players' range
                (`?range_seq=`), if any. Only pages on `SLIM_PROTOCOL` or later
                pass one.
            town_have: The same for its town graphs' range (`?town_range_seq=`).

        Returns:
            For each range: nothing when the page has its latest history, a
            `history_delta` when it has the one before, else the whole history.
            When the latest is stale, the first two are followed by a
            `history_stale`. When both ranges are the same, the page must have
            the same history for both.
        """
        frames = []
        for range_s in sorted({self.ranges.get(q, DEFAULT_RANGE), self.town_ranges.get(q, DEFAULT_RANGE)}):
            parts = self._parts(q, range_s)
            if range_s not in HISTORY_RANGES or parts == (False, False):
                continue
            used = [h for h, wanted in ((have, parts[0]), (town_have, parts[1])) if wanted]
            known = used[0] if used and all(h == used[0] for h in used) else None
            resumed = self._history_resume(town, range_s, self._format(q), parts, known)
            if resumed is not None:
                frames.extend(resumed)
                continue
            frame = self.history_frame(town, range_s, self.protos.get(q, 1), parts)
            if frame is not None:
                frames.append(frame)
        return frames

    def _history_resume(self, town: str, range_s: int, fmt: int, parts: Parts,
                        have: int | None) -> list[str] | None:
        """What a page that has history number `have` of `range_s` needs: none
        when it's the latest, its delta when it's the one before, then a
        `history_stale` if the latest is stale. None when only the whole will do."""
        if have is None or fmt < SLIM_PROTOCOL:
            return None
        key = f"{town}@{range_s}"
        self._advance_history(key)
        seq = self._history_seq.get(key)
        if seq is None:
            return None
        frames = []
        if have != seq:
            previous = self._previous_history.get(key)
            frame = self._history_delta_frame(key, fmt, parts) if previous and previous[0] == have else None
            if frame is None:
                return None
            frames.append(frame)
        if history_stale(self._latest_history[key]):
            # Loading until the bot's next one, like a whole stale history.
            frames.append(encode("history_stale", {"range": range_s, "seq": seq}))
        return frames

    def _history_delta_frame(self, key: str, fmt: int, parts: Parts,
                             deltas: dict[int, Any] | None = None) -> str | None:
        """The latest history of `key` as a `history_delta` from the previous one,
        encoded once per format and parts until the next (`deltas`: the deltas
        already made, by format). None when there's no previous or only the
        whole will do."""
        previous = self._previous_history.get(key)
        if previous is None:
            return None
        cache = self._history_deltas.setdefault(key, {})
        if (fmt, parts) not in cache:
            deltas = {} if deltas is None else deltas
            base, before = previous
            if fmt not in deltas:
                current = self._latest_history[key]
                deltas[fmt] = (history_delta(before, current, fmt) if fmt >= SLIM_PROTOCOL
                               else legacy_history_delta(before, current))
            delta = deltas[fmt]
            cache[fmt, parts] = None if delta is None else encode("history_delta", {
                "payload": _history_parts(delta, parts), "seq": self._history_seq[key], "base": base})
        return cache[fmt, parts]

    def _parts(self, q: asyncio.Queue[Outgoing | None], range_s: int) -> Parts:
        """What of the `range_s` history a viewer uses: (the players' rows, the
        town's graphs). Pages before the slim format never get the town's."""
        return (self.ranges.get(q) == range_s,
                self._format(q) >= SLIM_PROTOCOL and self.town_ranges.get(q) == range_s)

    def _history_whole(self, key: str, seq: int, fmt: int, parts: Parts = (True, True)) -> str:
        payload = _history_parts(self._latest_history[key], parts)
        body = self._whole_json(_parts_kind("history", parts), key, fmt, seq,
                                lambda: ws_history(payload, fmt) if fmt >= SLIM_PROTOCOL else payload)
        if history_stale(payload):
            return _frame("history", body, seq=seq, stale=True)
        return _frame("history", body, seq=seq)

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
        if before is not None and base is not None:
            self._previous_history[key] = (base, before)
        else:
            __ = self._previous_history.pop(key, None)
        __ = self._history_deltas.pop(key, None)
        town, _, range_text = key.partition("@")
        range_s = int(range_text) if range_text.isdigit() else 0
        frames: dict[tuple[int, Parts], str] = {}
        deltas: dict[int, Any] = {}
        for q in self.viewers.get(town, ()):
            parts = self._parts(q, range_s)
            if parts == (False, False):
                continue
            fmt = self._format(q)
            if (fmt, parts) not in frames:
                frames[fmt, parts] = (self._history_delta_frame(key, fmt, parts, deltas)
                                      or self._history_whole(key, seq, fmt, parts))
            _offer(q, frames[fmt, parts])

    def subscribe(self, town: str, range_s: int = DEFAULT_RANGE,
                  proto: int = 1, town_range: int = DEFAULT_RANGE) -> asyncio.Queue[Outgoing | None]:
        """Adds a viewer of `town`.

        Args:
            town: The town.
            range_s: Its graph range: `DEFAULT_RANGE` or one of `HISTORY_RANGES`.
            proto: Its page's protocol (`SLIM_PROTOCOL` or later reads the slim
                format, see `web/playerdelta.py`'s `wire_format`).
            town_range: Its town graphs' range, like `range_s`.

        Returns:
            The viewer's queue of messages.
        """
        q: asyncio.Queue[Outgoing | None] = asyncio.Queue(maxsize=QUEUE_SIZE)
        # Take in what the bot sent before adding the viewer: the viewer gets it
        # whole from `snapshot_frame` and `history_frame`, not queued as well.
        self._advance(town)
        for r in {range_s, town_range}:
            if r in HISTORY_RANGES:
                self._advance_history(f"{town}@{r}")
        first = town not in self.viewers
        self.viewers.setdefault(town, set()).add(q)
        self.protos[q] = proto
        if range_s in HISTORY_RANGES:
            self.ranges[q] = range_s
        if town_range in HISTORY_RANGES:
            self.town_ranges[q] = town_range
        if first:
            self._states[town] = self.state(town)
            self._demand_changed()
        self._history_demand_changed()
        return q

    def set_range(self, town: str, q: asyncio.Queue[Outgoing | None], range_s: int,
                  graphs: str = "players") -> str | None:
        """Moves a viewer's graphs (`graphs`: "players", or "town" for the town's
        graphs) to another range, over its open connection.

        The range's whole history, when the bot has sent it, goes in the
        viewer's queue, so it reaches the viewer before any delta that follows
        it; otherwise it comes as a `history` event once the bot sends it.

        Args:
            town: The viewer's town.
            q: The viewer's queue, from `subscribe`.
            range_s: `DEFAULT_RANGE` (the payload's own graphs) or one of `HISTORY_RANGES`.
            graphs: Which graphs: "players" or "town".

        Returns:
            The history message queued, or None.
        """
        if q not in self.viewers.get(town, ()):
            return None
        ranges = self.town_ranges if graphs == "town" else self.ranges
        if range_s in HISTORY_RANGES:
            # Take in what the bot sent before moving the viewer: it gets it whole below.
            self._advance_history(f"{town}@{range_s}")
            ranges[q] = range_s
        else:
            __ = ranges.pop(q, None)
        self._history_demand_changed()
        if range_s not in HISTORY_RANGES:
            return None
        frame = self.history_frame(town, range_s, self.protos.get(q, 1), self._parts(q, range_s))
        if frame is not None:
            _offer(q, frame)
        return frame

    def unsubscribe(self, town: str, q: asyncio.Queue[Outgoing | None]) -> None:
        queues = self.viewers.get(town)
        if queues is None:
            return
        queues.discard(q)
        __ = self.ranges.pop(q, None)
        __ = self.town_ranges.pop(q, None)
        __ = self.protos.pop(q, None)
        if not queues:
            del self.viewers[town]
            __ = self._states.pop(town, None)
            self._forget_json(town)
            self._demand_changed()
        self._history_demand_changed()

    def _demand_changed(self) -> None:
        if self.set_demand is not None:
            self.set_demand(TOPIC, set(self.viewers))

    def _history_keys(self) -> set[str]:
        return {
            f"{town}@{ranges[q]}"
            for town, queues in self.viewers.items() for q in queues
            for ranges in (self.ranges, self.town_ranges) if q in ranges
        }

    def _history_demand_changed(self) -> None:
        keys = self._history_keys()
        self._forget_histories(keys)
        if keys == self._history_demand:
            return
        self._history_demand = keys
        if self.set_demand is not None:
            self.set_demand(HISTORY_TOPIC, set(keys))

    def _forget_histories(self, watched: set[str]) -> None:
        """Of a range nobody watches, keeps only the latest history and its
        number, for `HISTORY_KEEP_S` after its last viewer left."""
        now = self.clock()
        for key in watched:
            __ = self._history_left.pop(key, None)
        for key in list(self._latest_history):
            if key in watched:
                continue
            __ = self._previous_history.pop(key, None)
            __ = self._history_deltas.pop(key, None)
            left = self._history_left.get(key)
            if left is None:
                self._history_left[key] = now
                self._forget_json(key)
            elif now - left > HISTORY_KEEP_S:
                del self._latest_history[key]
                del self._history_left[key]
                __ = self._history_seq.pop(key, None)

    def _on_history(self) -> None:
        for key in list(self._history_demand):
            self._advance_history(key)
        self._forget_histories(self._history_demand)

    def _on_push(self, topic: str) -> None:
        if topic in (HISTORY_TOPIC, "*"):
            self._on_history()
        if topic not in (TOPIC, TOWNS_TOPIC, "*"):
            return
        live_changed = self.store.live != self._live
        self._live = self.store.live
        for town, queues in self.viewers.items():
            changed = self._advance(town)
            if not (live_changed or changed):
                continue
            # Only a status that changed: most updates leave a town live.
            state = self.state(town)
            if state == self._states.get(town):
                continue
            self._states[town] = state
            frame = encode("status", state)
            for q in queues:
                _offer(q, frame)


# What of a history a viewer gets: (the players' rows, the town's graphs).
Parts = tuple[bool, bool]


def _parts_kind(kind: str, parts: Parts) -> str:
    return kind if parts == (True, True) else f"{kind}:{int(parts[0])}{int(parts[1])}"


# The town's graphs the players' graphs use too (the multiplier's changes are
# marked on them), kept in a history sent without the town's graphs.
PLAYER_TOWN_GRAPHS = ("mult",)


def _history_parts(history: Any, parts: Parts) -> Any:
    """A whole history or history delta with only `parts`: without the
    players' rows it has none (and a delta no `gone`), without the town's
    graphs only their `PLAYER_TOWN_GRAPHS` in `town_graphs` and
    `town_graphs_delta` (none of them without the rows either)."""
    if not isinstance(history, dict) or parts == (True, True):
        return history
    out = dict(history)
    if not parts[0]:
        out["rows"] = {}
        if "gone" in out:
            out["gone"] = []
    if not parts[1]:
        for key in ("town_graphs", "town_graphs_delta"):
            graphs = out.pop(key, None)
            kept = ({k: v for k, v in graphs.items() if k in PLAYER_TOWN_GRAPHS}
                    if parts[0] and isinstance(graphs, dict) else {})
            if kept:
                out[key] = kept
    return out


def history_stale(history: dict[str, Any], now: datetime | None = None) -> bool:
    """Whether a history is older than the bot lets one get while someone
    watches its range: `STALE_HISTORY_S`, or two steps if that's longer."""
    age = payload_age(history, now)
    step = history.get("step")
    step = step if isinstance(step, int) and not isinstance(step, bool) else 0
    return age is not None and age > max(STALE_HISTORY_S, 2 * step)


def _dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _frame(event: str, payload_json: str, **fields: Any) -> str:
    """The message `{"type": event, "data": {**fields, "payload": ...}}` around a
    payload already encoded, so a kept payload isn't encoded again."""
    head = _dumps(fields)[1:-1]
    comma = "," if head else ""
    return '{"type":' + _dumps(event) + ',"data":{' + head + comma + '"payload":' + payload_json + "}}"


def _offer(q: asyncio.Queue[Outgoing | None], event: Outgoing | None) -> None:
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
    if header.get("multiplier") and not isinstance(header.get("mult"), dict):
        # From a bot without `header.mult`: no bar, so the line stays.
        lines.append(("Global multiplier", header["multiplier"]))
    if header.get("boosts"):
        lines.append(("Boosts", header["boosts"]))
    if header.get("event"):
        lines.append(("Current event", header["event"]))
    if header.get("tower"):
        lines.append(("Tower", header["tower"]))
    # A pirate raid or treasure hunt on the banana island (v0.9.8.4a), a line each.
    mangrove = header.get("mangrove")
    for text in mangrove if isinstance(mangrove, list) else []:
        if text and isinstance(text, str):
            lines.append(("Banana island", text))
    return "".join(f'<div><span class="muted">{_esc(k)}:</span> {_esc(v)}</div>' for k, v in lines)


def _rank_bar(payload: dict[str, Any]) -> str:
    """The town's average combat level and its gate and break ranks on a linear
    scale (`header.rank`, see `playerlist.gate_rank_summary`), or "".

    Each rank is a column as wide as its levels (players.css has the widths,
    players.js sets them from `floors`); the progress and the marker are an SVG
    over them in level units, so nothing needs a `style` attribute.
    """
    rank = (payload.get("header") or {}).get("rank")
    if not isinstance(rank, dict) or not rank.get("floors"):
        return ""
    floors = rank["floors"]
    top = int(rank.get("max") or 999)
    level = max(1, min(top, int(rank.get("level") or 1)))
    order = [name for _, name in floors]
    current = order.index(rank["rank"]) if rank.get("rank") in order else -1
    cap = order.index(rank["cap"]) if rank.get("cap") in order else len(order)
    segs, labels = [], []
    for i, (floor, name) in enumerate(floors):
        end = floors[i + 1][0] - 1 if i + 1 < len(floors) else top
        state = "past" if i < current else "current" if i == current else "ahead"
        classes = f"pl-rank-seg is-{state}" + (" is-capped" if i > cap else "")
        title = f"{name}-rank: levels {floor:,}–{end:,}" + (" (above tower cap)" if i > cap else "")
        segs.append(f'<div class="{classes}" title="{_esc(title)}">{_esc(name)}</div>')
        labels.append(f"<span>{floor:,}</span>")
    width = top - 1
    x = level - 1
    svg = (f'<svg class="pl-rank-fill" viewBox="0 0 {width} 10" preserveAspectRatio="none" aria-hidden="true">'
           f'<rect class="pl-rank-progress" x="0" y="0" width="{x}" height="10"/>'
           f'<line class="pl-rank-marker" x1="{x}" x2="{x}" y1="0" y2="10" vector-effect="non-scaling-stroke"/>'
           f'</svg>')
    text = rank.get("text") or f"Avg combat level {level:,}"
    return (f'<div class="pl-rank-text">{_esc(text)}</div>'
            f'<div class="pl-rank-bar" role="img" aria-label="{_esc(text)}">{"".join(segs)}{svg}</div>'
            f'<div class="pl-rank-floors" aria-hidden="true">{"".join(labels)}</div>')


def _mult_bar(payload: dict[str, Any]) -> str:
    """The global multiplier beside the rank bar: a green bar of the time it has
    left (`header.mult`, see `playerlist.multiplier_summary`), or ""."""
    mult = (payload.get("header") or {}).get("mult")
    if not isinstance(mult, dict):
        return ""
    fill = max(0.0, min(1.0, float(mult.get("fill") or 0)))
    text = mult.get("text") or f"Global multiplier {mult.get('multiplier', 1)}x"
    left = mult.get("left") or ""
    event = mult.get("event") or ""
    label = ", ".join(x for x in (text, event, left) if x)
    svg = (f'<svg class="pl-mult-fill" viewBox="0 0 1000 10" preserveAspectRatio="none" aria-hidden="true">'
           f'<rect class="pl-mult-progress" x="0" y="0" width="{round(fill * 1000)}" height="10"/>'
           f'</svg>')
    return (f'<div class="pl-rank-text">{_esc(text)}</div>'
            f'<div class="pl-mult-bar{" is-on" if fill > 0 else ""}" role="img" aria-label="{_esc(label)}">'
            f'{svg}<span class="pl-mult-left">{_esc(left)}</span></div>'
            f'<div class="pl-rank-floors pl-mult-of" aria-hidden="true">'
            f'<span class="pl-mult-event">{_esc(event)}</span><span>{_esc(mult.get("of") or "")}</span></div>')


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


def _town_nav(town: str, towns: Iterable[str] | None) -> str:
    """Links to the bot's other towns' pages, or "" with fewer than two towns.

    players.js adds the page's view (its query string) to each link, so the
    sorting, columns, filters and ranges carry over to the town picked.
    """
    names = sorted({t for t in towns or () if TOWN_RE.match(t)} | {town})
    if len(names) < 2:
        return ""
    links = " ".join(
        f'<a class="button{" is-current" if name == town else ""}" href="/p/{_esc(name)}"'
        f'{' aria-current="page"' if name == town else ""}>[{_esc(name)}]</a>'
        for name in names
    )
    return f'<nav class="pl-towns" id="pl-towns" aria-label="Towns"><span class="muted">Towns:</span> {links}</nav>'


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
        parts.append(f"Last updated {stamp}.")
    elif state["state"] == "waiting":
        parts.append("Loading players…")
    return " ".join(p for p in parts if p)


def players_page(town: str, payload: dict[str, Any] | None, state: dict[str, Any],
                 seq: int | None = None, towns: Iterable[str] | None = None) -> str:
    """The whole `/p/<town>` page.

    The table is the bot's payload, for the page without JavaScript;
    `#pl-data` has it slim (`ws_snapshot` in the format of `LATEST_PROTOCOL`,
    the one today's `players.js` reads), with its number
    `seq`, which the script passes back when it connects so the payload isn't
    sent again. `towns` are the bot's towns, for the links to the others.
    """
    title = f"Players in {town}"
    has_rows = bool(payload and payload.get("columns"))
    body = _table(payload) if has_rows else ""
    header = _header_lines(payload) if payload else ""
    rank_bar = _rank_bar(payload) if payload else ""
    mult_bar = _mult_bar(payload) if payload else ""
    count = len((payload or {}).get("rows") or [])
    count_text = f"{count} {'player' if count == 1 else 'players'} total" if has_rows else ""
    data = _json_script({"payload": ws_snapshot(payload, LATEST_PROTOCOL), "age": payload_age(payload),
                         "state": state, "seq": seq})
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
        {_town_nav(town, towns)}
        <div class="pl-head" id="pl-head">{header}</div>
        <p class="live-status" id="pl-status" data-state="{_esc(state['state'])}">{_esc(_status_text(state, payload))}</p>
        <div class="pl-gauges">
            <div class="pl-mult" id="pl-mult"{"" if mult_bar else " hidden"}>{mult_bar}</div>
            <div class="pl-rank" id="pl-rank"{"" if rank_bar else " hidden"}>{rank_bar}</div>
        </div>
        <div class="pl-controls" id="pl-controls" hidden></div>
        <div class="pl-table-wrap" id="pl-wrap">{body}</div>
        <p class="muted" id="pl-empty" hidden>No matching players.</p>
        <p class="muted" id="pl-count">{_esc(count_text)}</p>
    </main>
    <script type="application/json" id="pl-data">{data}</script>
</body>

</html>
"""


def players_not_found_page(towns: Iterable[str] | None = None) -> str:
    names = sorted(t for t in towns or () if TOWN_RE.match(t))
    others = ""
    if names:
        links = " ".join(f'<a class="button" href="/p/{_esc(n)}">[{_esc(n)}]</a>' for n in names)
        others = f'\n        <p class="pl-towns"><span class="muted">Towns:</span> {links}</p>'
    return f"""{_head("Town not found")}
<body>
    <div class="top-bar-hover">
        <div class="top-bar single-line">
            <div class="left item-title-wrap"><span>404</span></div>
            <div class="right"><a href="/" class="button">[home]</a></div>
        </div>
    </div>
    <main class="simple-page">
        <h1>Town not found</h1>
        <p>No town with that name is tracked by this bot.</p>{others}
    </main>
</body>

</html>
"""
