"""Deltas of the player page's graphs: only the points a viewer doesn't have yet.

The bot sends each town's whole payload every 15 s, and each watched graph
range's whole history every minute or few. Most of either is graph points the
viewer already has: a refresh adds a point or two to each graph and may revise
the last couple (`bot/playerseries.py` fetches two steps again). So after the
first full payload the site sends a viewer deltas: the row text in full (it is
small), and for each graph that changed, `[cut, points]`, meaning "drop your
points from time `cut` on, then add these". A `cut` of None replaces the
graph. Graphs left out are unchanged. Points before the payload's window
(`live_window_start`, `history_window_start`: the same window the bot fills,
whole seconds) are aged out, not changes: the viewer drops those by itself.

Only payloads of version 2 or later have graph points in unix time, which a
delta needs; older ones always go whole.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any, Sequence

KINDS = ("exp", "dps", "hps")
DELTA_VERSION = 2
# The payload's own graphs: the bot's `playerlist.GRAPH_SECONDS` and the slack
# `graph_points` allows. `players.js` has the same numbers.
LIVE_RANGE_S = 600
LIVE_SLACK_S = 30

Points = Sequence[Sequence[float]]
Change = list  # [cut or None, points]

_MISSING = object()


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


def apply_change(old: Points | None, change: Change | None, min_t: float = float("-inf")) -> list:
    """`old` with `change` applied, without points before `min_t` (what `players.js` does)."""
    if change is None:
        points = [list(p) for p in old or []]
    else:
        cut, added = change
        kept = [] if cut is None else [list(p) for p in old or [] if p[0] < cut]
        points = kept + [list(p) for p in added]
    return [p for p in points if p[0] >= min_t]


def _versioned(payload: Any) -> bool:
    return isinstance(payload, dict) and isinstance(payload.get("v"), int) and payload["v"] >= DELTA_VERSION


def payload_delta(old: Any, new: Any) -> dict[str, Any] | None:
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
    return {**new, "rows": rows}


def history_delta(old: Any, new: Any) -> dict[str, Any] | None:
    """`new` history with each player's graphs as changes since `old` (every player
    `new` has is listed, so the ones left out are gone), or None when only the
    whole history will do."""
    if not (_versioned(old) and _versioned(new)):
        return None
    if old.get("range") != new.get("range") or old.get("step") != new.get("step"):
        return None
    since = history_window_start(new)
    if since is None:
        return None
    old_rows, new_rows = old.get("rows"), new.get("rows")
    if not isinstance(old_rows, dict) or not isinstance(new_rows, dict):
        return None
    rows: dict[str, dict[str, Change]] = {}
    for name, series in new_rows.items():
        had = old_rows.get(name) or {}
        series = series or {}
        changes = {}
        for kind in KINDS:
            change = series_change(had.get(kind), series.get(kind), since)
            if change is not None:
                changes[kind] = change
        rows[name] = changes
    return {**new, "rows": rows}
