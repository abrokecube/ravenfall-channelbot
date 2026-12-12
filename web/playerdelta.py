"""What the player page's viewers are sent: slim payloads, and deltas from one to the next.

The bot sends each town's whole payload every 10 s, and each watched graph
range's whole history every minute or few. Most of either is what the viewer
already has, so after the first whole payload the site sends deltas.

Graphs: each changed graph goes as `[cut, points]`, meaning "drop your points
from time `cut` on, then add these". A `cut` of None replaces the graph.
Graphs left out are unchanged. Points before the payload's window
(`live_window_start`, `history_window_start`: the same window the bot fills,
whole seconds) are aged out, not changes: the viewer drops those by itself.

Wire formats, picked by the page's protocol (`?proto=` on `/p/<town>/events`,
see `wire_format`): the legacy one, and the slim one, which each protocol from
`SLIM_PROTOCOL` on extends (`ws_snapshot`, `payload_delta`, `ws_history` and
`history_delta` take the protocol):

Legacy (protocol below `SLIM_PROTOCOL`, a page from before it): whole
snapshots and histories as the bot made them, `legacy_payload_delta` (every
row's text whole, its graphs as `series_delta`) and `legacy_history_delta`
(every player listed).

Slim (`SLIM_PROTOCOL`, today's `players.js`):

- `ws_snapshot`: the payload without what the page never reads (the braille
  graph cells) or can work out (sort keys that end in, or are, the player's
  lowercased name, and sort keys equal to another column's, listed in `slim`),
  without DPS and HPS graphs that are all zero, and with graphs `pack`ed.
- `payload_delta`: only what changed. Top-level fields are sent, except
  `BIG_FIELDS` that didn't change (named in `same`, kept by the viewer); `order`
  lists the players' names when they changed (a name left out is gone);
  `rows` maps each changed player's name to its changed fields: the dict fields
  (`ROW_DICTS`) as their changed keys, `skills` as `{index: levels}` or whole,
  others whole, and `series_delta` its changed graphs. A new player comes whole.
- `ws_history` and `history_delta` likewise: packed graphs without all-zero DPS
  and HPS ones, and a delta lists only the players whose graphs changed, and
  in `gone` the ones that left.
- The town's own graphs (`town_graphs`, by series name, see `bot/playerseries.py`
  `town_series_ids`) go packed in snapshots and histories, and in deltas as
  `town_graphs_delta`: each changed graph as `[cut, points]`, `[None, []]` for one gone.
  The legacy format leaves them out (those pages don't draw them).

Protocol 4 (`COMPACT_PROTOCOL`) extends the slim format:

- Graphs go `pack_compact`ed: lossless segments on the graph's most common
  gap, `{"t", "s", "v"}` for one and `{"s": step, "g": [[first time, values], ...]}`
  for several (a point off the grid, or more than `PACK_MAX_GAP` missing in a
  row, starts a new one), and in the values a run of `PACK_MIN_RUN` or more of
  one value as `[value, count]`.
- A changed graph in a delta (`compact_change`) is `[cut, packed]`, or just
  `packed` when `cut` is its first point's time (or the graph is new), or just
  a time `t` for one new point at `t` with the value of the point before it.
- Number sort keys the page reads from their cells: `slim` lists in `num` the
  columns where every row's key is `[-n]` for its cell's number `n` (`cell_number`:
  `1,234`, `1.5`, `8,808,108 exp/h`), or `[0]` for an empty cell, and rows leave those keys out.
- The training cell built on the page: a row with `train` (the `skills` indexes of
  the skills it trains, see `bot/playerlist.py` `training_indexes`) leaves out
  `cells.training` when `training_cell` makes the same text from its `skills`.
  The slim format of protocol 3 leaves `train` out.

`pack` sends a graph whose points sit on a regular grid as
`{"t": first time, "s": step, "v": [values, null for a missing point]}`
instead of repeating each ten-digit unix time; `unpack` reads either form.

Only payloads of version 2 or later have graph points in unix time, which a
delta needs; older ones always go whole.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any, Sequence

# `state` is each player's state codes (`bot/playerseries.py` STATE_CODE), for the event strip;
# coins, kills, rest and level are `bot/playerseries.py`'s PLAYER_KINDS.
KINDS = ("exp", "dps", "hps", "state", "coins", "kills", "rest", "level")
# Graphs dropped when every value is zero: most players never fight or heal.
ZERO_KINDS = ("dps", "hps", "coins", "kills", "rest")
DELTA_VERSION = 2
# The first page protocol that reads the slim format, the one that extends it
# (see the module), and the newest, which today's `players.js` sends.
SLIM_PROTOCOL = 3
COMPACT_PROTOCOL = 4
LATEST_PROTOCOL = COMPACT_PROTOCOL
# The payload's own graphs: the bot's `playerlist.GRAPH_SECONDS` and the slack
# `graph_points` allows. `players.js` has the same numbers.
LIVE_RANGE_S = 600
LIVE_SLACK_S = 30
# The cells the page draws as SVG from `series` (only the page without JavaScript reads these).
BRAILLE_CELLS = ("graph", "dpsgraph", "hpsgraph", "coingraph", "killgraph", "restgraph", "levelgraph")
# Sort keys that are always another column's (`playerlist.COLUMN_SORTS`): sent once.
KEY_ALIASES = {"graph": "exprate", "dpsgraph": "dps", "hpsgraph": "hps", "coingraph": "coinrate",
               "killgraph": "killrate", "restgraph": "rest"}
# Top-level payload fields a delta sends only when they changed.
BIG_FIELDS = ("header", "columns", "skills", "slim")
# Row fields that are dicts: a delta sends their changed keys.
ROW_DICTS = ("cells", "keys", "groups", "group_keys", "filters")
# The fewest points worth packing, and how sparse a grid may be (slots per point).
PACK_MIN_POINTS = 3
PACK_MAX_SPARSITY = 2.0
# `pack_compact`: the most missing points (nulls) a segment fills in before a
# gap starts a new one, and the shortest run of one value sent as `[value, count]`.
PACK_MAX_GAP = 3
PACK_MIN_RUN = 3

# A cell the page reads a sort key from: a number with commas and decimals, and
# maybe a word after it (`players.js` NUM_CELL is the same).
NUM_CELL = re.compile(r"(-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+))(\.[0-9]+)?(?: [A-Za-z/]+)?")

Points = Sequence[Sequence[float]]
Change = list  # [cut or None, points]

_MISSING = object()


def wire_format(proto: int) -> int:
    """The wire format a page on protocol `proto` reads: 1 for the legacy one,
    else its protocol, up to `LATEST_PROTOCOL` (a newer page reads the newest)."""
    return 1 if proto < SLIM_PROTOCOL else min(proto, LATEST_PROTOCOL)


def _unix(at: Any) -> float | None:
    try:
        when = datetime.fromisoformat(str(at))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.timestamp()


def live_window_start(payload: dict[str, Any]) -> float | None:
    """The oldest time a payload's graphs keep, or None without a good `at`."""
    at = _unix(payload.get("at"))
    return None if at is None else math.floor(at) - LIVE_RANGE_S - LIVE_SLACK_S


def history_window_start(history: dict[str, Any]) -> float | None:
    """The oldest time a history's graphs keep, or None without a good `at`, `range` and `step`."""
    at = _unix(history.get("at"))
    range_s, step = history.get("range"), history.get("step")
    if at is None or not isinstance(range_s, int) or not isinstance(step, int):
        return None
    return math.floor(at) - range_s - max(30, step)


def series_change(old: Points | None, new: Points | None, since: float = -math.inf) -> Change | None:
    """How to turn `old` into `new` from time `since` on, or None when nothing changed.

    Points before `since` are aged out: the viewer drops those by itself.
    """
    old = [p for p in old or [] if p[0] >= since]
    new = [p for p in new or [] if p[0] >= since]
    if not new:
        return [None, []] if old else None
    if not old:
        return [None, [list(p) for p in new]]
    have = {p[0]: p[1] for p in old}
    cut: float | None = None
    for t, v in new:
        if have.get(t, _MISSING) != v:
            cut = t
            break
    present = {p[0] for p in new}
    for t, _ in old:
        if t not in present and (cut is None or t < cut):
            cut = t
    if cut is None:
        return None
    return [cut, [list(p) for p in new if p[0] >= cut]]


def apply_change(old: Points | None, change: Any, min_t: float = float("-inf")) -> list:
    """`old` with `change` applied, without points before `min_t` (what `players.js` does).

    The change may be in any protocol's form (see `compact_change`), its points packed.
    """
    points = [list(p) for p in old or []]
    if _is_time(change):
        kept = [p for p in points if p[0] < change]
        points = kept + [[change, kept[-1][1]]] if kept else kept
    elif _is_bare(change):
        added = unpack(change)
        if added:
            points = [p for p in points if p[0] < added[0][0]] + added
    elif change is not None:
        cut, added = change
        kept = [] if cut is None else [p for p in points if p[0] < cut]
        points = kept + unpack(added)
    return [p for p in points if p[0] >= min_t]


def _is_time(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _is_bare(change: Any) -> bool:
    """Whether a change is protocol 4's packed graph alone (`compact_change`), not `[cut, points]`."""
    return isinstance(change, dict) or (isinstance(change, list) and bool(change) and isinstance(change[0], list))


def _same(a: Any, b: Any) -> bool:
    """Equal and of one type, so JSON writes both alike (1 and 1.0 aren't)."""
    return type(a) is type(b) and a == b


def compact_change(old: Points | None, change: Change, since: float = -math.inf) -> Any:
    """`change` (`series_change(old, new, since)`) in protocol 4's form, its points
    `pack_compact`ed: `[cut, packed]`, or `packed` alone when `cut` is its first
    point's time or None (a new graph: the viewer has no point from `since` on),
    or the time `t` alone for one new point at `t` with the value of `old`'s
    point before it (the viewer has that point: it's from `since` on).
    """
    cut, added = change
    if not added:
        return [cut, []]
    if cut is not None and added[0][0] != cut:
        return [cut, pack_compact(added)]
    if cut is not None and len(added) == 1:
        before = [p for p in old or [] if since <= p[0] < cut]
        if before and _same(before[-1][1], added[0][1]):
            return added[0][0]
    return pack_compact(added)


def _encoded(old: Points | None, change: Change, since: float, proto: int) -> Any:
    """`change` as a page on protocol `proto` reads it."""
    if proto >= COMPACT_PROTOCOL:
        return compact_change(old, change, since)
    return [change[0], pack(change[1])]


# Packed graphs


def pack(points: Points | None) -> Any:
    """`points` as `{"t", "s", "v"}` when they sit on a regular grid of whole
    seconds and that's shorter, else as they are (a list of `[t, v]`).

    The grid's step is the greatest common divisor of the gaps between points;
    a missing point inside the grid is a null value. A graph whose points are
    too few, not whole seconds, out of order or too sparse on its grid stays a list.
    """
    pts = [list(p) for p in points or []]
    if len(pts) < PACK_MIN_POINTS:
        return pts
    times = _whole_times(pts)
    if times is None:
        return pts
    step = 0
    for a, b in zip(times, times[1:]):
        if b <= a:
            return pts
        step = math.gcd(step, b - a)
    slots = (times[-1] - times[0]) // step + 1
    if slots > PACK_MAX_SPARSITY * len(pts):
        return pts
    values: list[Any] = [None] * slots
    for t, (_, v) in zip(times, pts):
        values[(t - times[0]) // step] = v
    return {"t": times[0], "s": step, "v": values}


def _whole_times(pts: list) -> list[int] | None:
    """The points' times as ints, or None when one isn't a whole number of seconds."""
    times: list[int] = []
    for t, _ in pts:
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or t != int(t):
            return None
        times.append(int(t))
    return times


def pack_compact(points: Points | None) -> Any:
    """`points` in protocol 4's packed form, which unpacks to exactly them.

    The step is the most common gap (the smallest of the most common). Points
    a step or a few apart go in one segment, missing ones as null (at most
    `PACK_MAX_GAP` in a row); any other gap, such as a point off the grid,
    starts a new segment at its own time. A run of `PACK_MIN_RUN` or more of one
    value goes as `[value, count]`. One segment is `{"t", "s", "v"}` (as `pack`'s),
    several are `{"s": step, "g": [[first time, values], ...]}`. Too few points,
    times out of order or not whole seconds, a value that's a list or dict, or
    segments of mostly one point: a list of `[t, v]` as they are.
    """
    pts = [list(p) for p in points or []]
    if len(pts) < PACK_MIN_POINTS:
        return pts
    times = _whole_times(pts)
    if times is None or any(isinstance(p[1], (list, dict)) for p in pts):
        return pts
    gaps: dict[int, int] = {}
    for a, b in zip(times, times[1:]):
        if b <= a:
            return pts
        gaps[b - a] = gaps.get(b - a, 0) + 1
    most = max(gaps.values())
    step = min(g for g, n in gaps.items() if n == most)
    segments: list[list[Any]] = [[times[0], [pts[0][1]]]]
    for prev, t, (_, v) in zip(times, times[1:], pts[1:]):
        missing = (t - prev) // step - 1
        if (t - prev) % step == 0 and missing <= PACK_MAX_GAP:
            segments[-1][1].extend([None] * missing + [v])
        else:
            segments.append([t, [v]])
    if 2 * len(segments) > len(pts):
        return pts
    for seg in segments:
        seg[1] = _runs(seg[1])
    if len(segments) == 1:
        return {"t": segments[0][0], "s": step, "v": segments[0][1]}
    return {"s": step, "g": segments}


def _runs(values: list) -> list:
    """`values` with each run of `PACK_MIN_RUN` or more of one (not null) as `[value, count]`."""
    out: list = []
    i = 0
    while i < len(values):
        j = i + 1
        while j < len(values) and _same(values[j], values[i]):
            j += 1
        if j - i >= PACK_MIN_RUN and values[i] is not None:
            out.append([values[i], j - i])
        else:
            out.extend(values[i:j])
        i = j
    return out


def _segment(t0: Any, step: Any, values: Any) -> list | None:
    """The points of one packed segment, or None when it isn't one. A value
    `[v, n]` is `v` n times (`pack_compact`), a null a missing point."""
    if not _is_time(t0) or not _is_time(step) or not isinstance(values, list):
        return None
    out = []
    i = 0
    for v in values:
        if isinstance(v, list):
            if len(v) != 2 or not isinstance(v[1], int) or isinstance(v[1], bool):
                return None
            for _ in range(max(0, v[1])):
                out.append([t0 + i * step, v[0]])
                i += 1
            continue
        if v is not None:
            out.append([t0 + i * step, v])
        i += 1
    return out


def unpack(packed: Any) -> list:
    """The `[t, v]` points of a graph sent any way (see `pack` and `pack_compact`)."""
    if isinstance(packed, dict):
        segments = packed.get("g") if "g" in packed else [[packed.get("t"), packed.get("v")]]
        if not isinstance(segments, list):
            return []
        out = []
        for seg in segments:
            points = _segment(seg[0], packed.get("s"), seg[1]) if isinstance(seg, list) and len(seg) == 2 else None
            if points is None:
                return []
            out.extend(points)
        return out
    return [list(p) for p in packed or []]


def _trimmed(series: Any) -> dict[str, list]:
    """A row's graphs as lists, without empty ones and all-zero DPS and HPS ones."""
    if not isinstance(series, dict):
        return {}
    out = {}
    for kind in KINDS:
        points = series.get(kind) or []
        if not points:
            continue
        if kind in ZERO_KINDS and all(p[1] == 0 for p in points):
            continue
        out[kind] = points
    return out


def _packed(series: dict[str, list], proto: int) -> dict[str, Any]:
    packer = pack_compact if proto >= COMPACT_PROTOCOL else pack
    return {kind: packer(points) for kind, points in series.items()}


def _town(payload: Any) -> dict[str, list]:
    town = payload.get("town_graphs") if isinstance(payload, dict) else None
    return {k: v for k, v in town.items() if v} if isinstance(town, dict) else {}


def _town_changes(old: Any, new: Any, since: float, proto: int) -> dict[str, Any]:
    """Each changed town graph from payload or history `old` to `new`, as protocol `proto` sends it."""
    had, has = _town(old), _town(new)
    changes = {}
    for name in [*has, *(n for n in had if n not in has)]:
        change = series_change(had.get(name), has.get(name), since)
        if change is not None:
            changes[name] = _encoded(had.get(name), change, since, proto)
    return changes


def _without_town(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k != "town_graphs"}


def _changes(old: Any, new: Any, since: float, proto: int) -> dict[str, Any]:
    """Each changed graph of a row (both sides `_trimmed` first), as protocol `proto` sends it."""
    had, has = _trimmed(old), _trimmed(new)
    changes = {}
    for kind in KINDS:
        change = series_change(had.get(kind), has.get(kind), since)
        if change is not None:
            changes[kind] = _encoded(had.get(kind), change, since, proto)
    return changes


# Slim payloads


def _versioned(payload: Any) -> bool:
    return isinstance(payload, dict) and isinstance(payload.get("v"), int) and payload["v"] >= DELTA_VERSION


def cell_number(text: Any) -> float | None:
    """The number a cell shows (`NUM_CELL`), 0 for an empty one, None for any other
    text. `players.js` `cellNumber` reads it the same."""
    if text == "":
        return 0.0
    m = NUM_CELL.fullmatch(text) if isinstance(text, str) else None
    return float(m.group(1).replace(",", "") + (m.group(2) or "")) if m else None


def permille_text(p: int) -> str:
    """Tenths of a percent as text, `47.2%` (`bot/playerlist.py` `permille_text`, `players.js` `permilleText`)."""
    sign = "-" if p < 0 else ""
    p = abs(p)
    return f"{sign}{p // 10}.{p % 10}%"


def training_cell(names: Any, skills: Any, train: Any) -> str | None:
    """The training cell `players.js` (`trainingCell`) builds from a row's `skills`
    (each [level, level with bonus, progress in tenths of a percent]) and `train`,
    like `Ranged 169 [+13] (99.4%), Health 821 (89.6%)`; None when it can't."""
    if not isinstance(names, list) or not isinstance(skills, list) or not isinstance(train, list):
        return None
    parts = []
    for i in train:
        if isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < min(len(names), len(skills)):
            return None
        s = skills[i]
        if not (isinstance(s, list) and len(s) == 3 and all(isinstance(x, int) and not isinstance(x, bool) for x in s)):
            return None
        level, bonus, progress = s
        extra = f" [+{bonus - level}]" if bonus > level else ""
        parts.append(f"{names[i]} {level}{extra} ({permille_text(progress)})")
    return ", ".join(parts)


def _is_num_key(key: Any, cell: Any) -> bool:
    if not (isinstance(key, list) and len(key) == 1):
        return False
    v, n = key[0], cell_number(cell)
    return n is not None and isinstance(v, (int, float)) and not isinstance(v, bool) and v == -n


def _slim_meta(rows: list[dict[str, Any]], proto: int = SLIM_PROTOCOL) -> dict[str, Any]:
    """Which sort keys every row can do without: `alias` (equal to another
    column's), `ties` (a list ending in the lowercased name) and `names` (the
    lowercased name itself). Only for ASCII names, which JavaScript lowercases
    the same. From `COMPACT_PROTOCOL` on also `num`: keys the page reads from
    their cells (see `cell_number`; checked without the name, so only `ties` ones)."""
    if not rows or not all(isinstance(r.get("name"), str) and r["name"].isascii() for r in rows):
        empty: dict[str, Any] = {"alias": {}, "ties": [], "names": []}
        if proto >= COMPACT_PROTOCOL:
            empty["num"] = []
        return empty
    keys = [r.get("keys") if isinstance(r.get("keys"), dict) else {} for r in rows]
    alias = {
        a: b for a, b in KEY_ALIASES.items()
        if all(a in k and b in k and k[a] == k[b] for k in keys)
    }
    common = set(keys[0]).intersection(*keys[1:]) - set(alias)
    ties, names = [], []
    for key_id in sorted(common):
        lowered = [(k[key_id], r["name"].lower()) for k, r in zip(keys, rows)]
        if all(v == name for v, name in lowered):
            names.append(key_id)
        elif all(isinstance(v, list) and v and v[-1] == name for v, name in lowered):
            ties.append(key_id)
    meta: dict[str, Any] = {"alias": alias, "ties": ties, "names": names}
    if proto >= COMPACT_PROTOCOL:
        cells = [r.get("cells") if isinstance(r.get("cells"), dict) else {} for r in rows]
        meta["num"] = [
            key_id for key_id in ties
            if key_id not in BRAILLE_CELLS
            and all(_is_num_key(k[key_id][:-1], c.get(key_id)) for k, c in zip(keys, cells))
        ]
    return meta


def _slim_row(row: dict[str, Any], meta: dict[str, Any], skill_names: Any = None) -> dict[str, Any]:
    out = {k: v for k, v in row.items() if k != "series"}
    compact = "num" in meta
    cells = row.get("cells")
    if isinstance(cells, dict):
        out["cells"] = {k: v for k, v in cells.items() if k not in BRAILLE_CELLS}
        if compact and "training" in cells and cells["training"] == training_cell(
                skill_names, row.get("skills"), row.get("train")):
            del out["cells"]["training"]
    if not compact:
        out.pop("train", None)
    keys = row.get("keys")
    if isinstance(keys, dict):
        slim: dict[str, Any] = {}
        for k, v in keys.items():
            if k in meta["alias"] or k in meta["names"] or k in meta.get("num", ()):
                continue
            slim[k] = v[:-1] if k in meta["ties"] else v
        out["keys"] = slim
    return out


def _slim(payload: dict[str, Any], proto: int = SLIM_PROTOCOL) -> dict[str, Any] | None:
    """The payload in the slim format of protocol `proto` without its graphs (rows
    keep `series` trimmed but not packed), or None when it isn't one that can be slimmed."""
    if not _versioned(payload) or not isinstance(payload.get("rows"), list):
        return None
    if not all(isinstance(r, dict) for r in payload["rows"]):
        return None
    meta = _slim_meta(payload["rows"], proto)
    rows = []
    for r in payload["rows"]:
        row = _slim_row(r, meta, payload.get("skills"))
        row["series"] = _trimmed(r.get("series"))
        rows.append(row)
    return {**payload, "slim": meta, "rows": rows}


def ws_snapshot(payload: Any, proto: int = SLIM_PROTOCOL) -> Any:
    """The whole payload for the page's script, in the slim format of protocol
    `proto` (see the module).

    A payload before version 2 (or not a table) goes as it is. The page
    without JavaScript (`web/players.py`'s table) uses the bot's payload, not this.
    """
    slim = _slim(payload, proto)
    if slim is None:
        return payload
    for row in slim["rows"]:
        row["series"] = _packed(row["series"], proto)
    if "town_graphs" in slim:
        slim["town_graphs"] = _packed(_town(slim), proto)
    return slim


def _row_patch(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any] | None:
    """The fields of a slim row that changed, or None when a field or key went
    away (the payload then goes whole: it doesn't happen between two of the bot's)."""
    if (old.keys() - new.keys()) - {"series"}:
        return None
    patch: dict[str, Any] = {}
    for k, v in new.items():
        if k in ("name", "series"):
            continue
        ov = old.get(k, _MISSING)
        if ov == v:
            continue
        if ov is _MISSING:
            patch[k] = v
        elif k in ROW_DICTS and isinstance(v, dict) and isinstance(ov, dict):
            if ov.keys() - v.keys():
                return None
            patch[k] = {kk: vv for kk, vv in v.items() if ov.get(kk, _MISSING) != vv}
        elif k == "skills" and isinstance(v, list) and isinstance(ov, list) and len(v) == len(ov):
            patch[k] = {str(i): b for i, (a, b) in enumerate(zip(ov, v)) if a != b}
        else:
            patch[k] = v
    return patch


def payload_delta(old: Any, new: Any, proto: int = SLIM_PROTOCOL) -> dict[str, Any] | None:
    """What changed from `old` to `new`, in the slim format of protocol `proto` (see the module),
    or None when only the whole payload will do."""
    if not (_versioned(old) and _versioned(new)):
        return None
    since = live_window_start(new)
    if since is None:
        return None
    before, after = _slim(old, proto), _slim(new, proto)
    if before is None or after is None:
        return None
    old_names = [r.get("name") for r in before["rows"]]
    new_names = [r.get("name") for r in after["rows"]]
    if not all(isinstance(n, str) for n in old_names + new_names):
        return None
    if len(set(old_names)) != len(old_names) or len(set(new_names)) != len(new_names):
        return None
    had = dict(zip(old_names, before["rows"]))
    rows: dict[str, dict[str, Any]] = {}
    for name, row in zip(new_names, after["rows"]):
        prev = had.get(name)
        if prev is None:
            patch = {k: v for k, v in row.items() if k not in ("name", "series")}
        else:
            patch = _row_patch(prev, row)
            if patch is None:
                return None
        changes = _changes(prev.get("series") if prev else None, row.get("series"), since, proto)
        if changes:
            patch["series_delta"] = changes
        if patch or prev is None:
            rows[name] = patch
    out = {
        k: v for k, v in after.items()
        if k not in ("rows", "town_graphs") and not (k in BIG_FIELDS and k in before and before[k] == v)
    }
    town = _town_changes(old, new, since, proto)
    if town:
        out["town_graphs_delta"] = town
    out["same"] = [k for k in BIG_FIELDS if k in after and k in before and before[k] == after[k]]
    if old_names != new_names:
        out["order"] = new_names
    out["rows"] = rows
    return out


# Histories


def ws_history(history: Any, proto: int = SLIM_PROTOCOL) -> Any:
    """The whole history for the page's script in the slim format of protocol
    `proto`: packed graphs, without all-zero DPS and HPS ones. One before
    version 2 goes as it is."""
    if not _versioned(history) or not isinstance(history.get("rows"), dict):
        return history
    rows = {name: _packed(_trimmed(series), proto) for name, series in history["rows"].items()}
    out = {**history, "rows": rows}
    if "town_graphs" in out:
        out["town_graphs"] = _packed(_town(history), proto)
    return out


def _comparable(old: Any, new: Any) -> bool:
    return (_versioned(old) and _versioned(new) and old.get("range") == new.get("range")
            and old.get("step") == new.get("step") and isinstance(old.get("rows"), dict)
            and isinstance(new.get("rows"), dict))


def history_delta(old: Any, new: Any, proto: int = SLIM_PROTOCOL) -> dict[str, Any] | None:
    """`new` history as changes since `old` in the slim format of protocol `proto`: `rows` has only
    the players whose graphs changed (packed), `gone` the ones `new` hasn't.
    None when only the whole history will do."""
    if not _comparable(old, new):
        return None
    since = history_window_start(new)
    if since is None:
        return None
    old_rows, new_rows = old["rows"], new["rows"]
    rows: dict[str, dict[str, Change]] = {}
    for name, series in new_rows.items():
        changes = _changes(old_rows.get(name), series, since, proto)
        if changes:
            rows[name] = changes
    gone = [name for name in old_rows if name not in new_rows]
    out = {**_without_town(new), "rows": rows, "gone": gone}
    town = _town_changes(old, new, since, proto)
    if town:
        out["town_graphs_delta"] = town
    return out


# The legacy format, for pages from before the slim one


def legacy_payload_delta(old: Any, new: Any) -> dict[str, Any] | None:
    """`new` with each row's `series` replaced by `series_delta` (the changed graphs
    since `old`), or None when only the whole payload will do."""
    if not (_versioned(old) and _versioned(new)):
        return None
    since = live_window_start(new)
    if since is None:
        return None
    old_rows, new_rows = old.get("rows"), new.get("rows")
    if not isinstance(old_rows, list) or not isinstance(new_rows, list):
        return None
    before = {r.get("name"): (r.get("series") or {}) for r in old_rows if isinstance(r, dict)}
    rows = []
    for r in new_rows:
        if not isinstance(r, dict):
            return None
        had = before.get(r.get("name"), {})
        series = r.get("series") or {}
        changes = {}
        for kind in KINDS:
            change = series_change(had.get(kind), series.get(kind), since)
            if change is not None:
                changes[kind] = change
        row = {k: v for k, v in r.items() if k != "series"}
        row["series_delta"] = changes
        rows.append(row)
    return {**_without_town(new), "rows": rows}


def legacy_history_delta(old: Any, new: Any) -> dict[str, Any] | None:
    """`new` history with each player's graphs as changes since `old` (every player
    `new` has is listed, so the ones left out are gone), or None when only the
    whole history will do."""
    if not _comparable(old, new):
        return None
    since = history_window_start(new)
    if since is None:
        return None
    rows: dict[str, dict[str, Change]] = {}
    for name, series in new["rows"].items():
        had = old["rows"].get(name) or {}
        series = series or {}
        changes = {}
        for kind in KINDS:
            change = series_change(had.get(kind), series.get(kind), since)
            if change is not None:
                changes[kind] = change
        rows[name] = changes
    return {**_without_town(new), "rows": rows}
