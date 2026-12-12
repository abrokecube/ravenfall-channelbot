"""What the player page's viewers are sent (`web/playerdelta.py`), and the
hub's encoded messages (`web/players.py`'s `PlayerHub`)."""

from __future__ import annotations

import asyncio
import copy
import json
import math
import random
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from web.playerdelta import (
    COMPACT_PROTOCOL,
    LATEST_PROTOCOL,
    SLIM_PROTOCOL,
    apply_change,
    cell_number,
    compact_change,
    history_delta,
    legacy_history_delta,
    legacy_payload_delta,
    pack,
    pack_compact,
    payload_delta,
    permille_text,
    series_change,
    training_cell,
    unpack,
    wire_format,
    ws_history,
    ws_snapshot,
)
from web.players import HISTORY_TOPIC, TOPIC, TOWNS_TOPIC, PlayerHub, history_stale
from web.push import PushStore


def pts(*pairs):
    return [[t, v] for t, v in pairs]


class SeriesChange(unittest.TestCase):
    def test_unchanged(self):
        self.assertIsNone(series_change(pts((0, 1), (20, 2)), pts((0, 1), (20, 2))))
        self.assertIsNone(series_change(None, []))
        self.assertIsNone(series_change([], None))

    def test_new_points_only(self):
        old = pts((0, 1), (20, 2), (40, 3))
        new = pts((20, 2), (40, 3), (60, 4))  # 0 aged out, 60 is new
        self.assertEqual(series_change(old, new, since=10), [60, pts((60, 4))])

    def test_a_point_missing_inside_the_window_is_a_change(self):
        old = pts((0, 1), (20, 2), (40, 3))
        new = pts((20, 2), (40, 3))
        self.assertEqual(series_change(old, new, since=-10), [0, pts((20, 2), (40, 3))])
        self.assertIsNone(series_change(old, new, since=10))

    def test_revised_point(self):
        old = pts((0, 1), (20, 2), (40, 3))
        new = pts((0, 1), (20, 2), (40, 3.5), (60, 4))
        self.assertEqual(series_change(old, new), [40, pts((40, 3.5), (60, 4))])

    def test_removed_point_in_the_middle(self):
        old = pts((0, 1), (20, 2), (40, 3))
        new = pts((0, 1), (40, 3))
        self.assertEqual(series_change(old, new), [20, pts((40, 3))])

    def test_from_nothing_and_to_nothing(self):
        self.assertEqual(series_change(None, pts((0, 1))), [None, pts((0, 1))])
        self.assertEqual(series_change(pts((0, 1)), []), [None, []])

    def test_applying_gives_the_new_series(self):
        rng = random.Random(7)
        for _ in range(500):
            start = rng.randrange(0, 10) * 20
            old = [[t, rng.choice([1, 2, 3])] for t in range(start, start + 20 * rng.randrange(0, 12), 20)
                   if rng.random() > 0.15]
            shift = rng.randrange(0, 5) * 20
            new = [[t, rng.choice([1, 2, 3])] if rng.random() < 0.2 else [t, dict(old).get(t, 9)]
                   for t in range(start + shift, start + shift + 20 * rng.randrange(0, 12), 20)
                   if rng.random() > 0.15]
            since = start + shift - 10
            new = [p for p in new if p[0] >= since]
            change = series_change(old, new, since)
            self.assertEqual(apply_change(old, change, since), new, (old, new, change))
            packed = None if change is None else [change[0], pack(change[1])]
            self.assertEqual(apply_change(old, packed, since), new, "packed points apply the same")


class Packing(unittest.TestCase):
    T = 1_800_000_000

    def test_a_regular_grid_packs_with_nulls_for_gaps(self):
        T = self.T
        points = pts((T, 1), (T + 20, 2), (T + 60, 4), (T + 80, 5))
        self.assertEqual(pack(points), {"t": T, "s": 20, "v": [1, 2, None, 4, 5]})
        self.assertEqual(unpack(pack(points)), points)

    def test_lists_stay_lists(self):
        T = self.T
        self.assertEqual(pack([]), [])
        self.assertEqual(pack(None), [])
        self.assertEqual(pack(pts((T, 1), (T + 20, 2))), pts((T, 1), (T + 20, 2)), "too few to bother")
        self.assertEqual(pack(pts((T, 1), (T + 0.5, 2), (T + 1, 3))), pts((T, 1), (T + 0.5, 2), (T + 1, 3)),
                         "not whole seconds")
        self.assertEqual(pack(pts((T, 1), (T + 40, 2), (T + 20, 3))), pts((T, 1), (T + 40, 2), (T + 20, 3)),
                         "out of order")
        sparse = pts((T, 1), (T + 1, 2), (T + 1000, 3))
        self.assertEqual(pack(sparse), sparse, "mostly gaps")
        self.assertEqual(pack(pts((T, 1), (T, 2), (T + 1, 3))), pts((T, 1), (T, 2), (T + 1, 3)), "repeated time")

    def test_irregular_times_still_round_trip(self):
        rng = random.Random(11)
        for _ in range(300):
            t = self.T
            points = []
            for _ in range(rng.randrange(0, 40)):
                t += rng.choice([15, 15, 15, 30, 16, 14])
                points.append([t, rng.choice([0, 1.5, 200, 3e6])])
            self.assertEqual(unpack(pack(points)), points)

    def test_packing_shrinks_a_day_of_points(self):
        T = self.T
        points = [[T + 576 * k, 12300 + k] for k in range(150)]
        self.assertLess(len(json.dumps(pack(points))), len(json.dumps(points)) / 2)

    def test_unpack_takes_nonsense_as_nothing(self):
        self.assertEqual(unpack({"t": "x", "s": 1, "v": [1]}), [])
        self.assertEqual(unpack(None), [])


class CompactGraphs(unittest.TestCase):
    """Protocol 4's graphs: `pack_compact` and `compact_change`."""
    T = 1_800_000_000

    def test_a_point_off_the_grid_starts_a_segment(self):
        T = self.T
        # A whole fetch 10 s off the grid, then the refreshes on it (what the bot sent).
        points = pts((T + 10, 1), (T + 30, 2), (T + 50, 3), (T + 60, 4), (T + 80, 5), (T + 140, 6))
        packed = pack_compact(points)
        self.assertEqual(packed, {"s": 20, "g": [[T + 10, [1, 2, 3]], [T + 60, [4, 5, None, None, 6]]]})
        self.assertEqual(unpack(packed), points)
        self.assertEqual(unpack(pack(points)), points)
        self.assertIsInstance(pack(points), list, "protocol 3 can't pack it")

    def test_one_segment_is_the_old_form(self):
        T = self.T
        points = pts((T, 1), (T + 24, 2), (T + 72, 4))
        self.assertEqual(pack_compact(points), {"t": T, "s": 24, "v": [1, 2, None, 4]})

    def test_runs_of_one_value(self):
        T = self.T
        points = [[T + 20 * k, v] for k, v in enumerate([7, 7, 7, 7, 3, 3, 1.0, 1.0, 1.0, 1, 1, 1])]
        packed = pack_compact(points)
        self.assertEqual(packed, {"t": T, "s": 20, "v": [[7, 4], 3, 3, [1.0, 3], [1, 3]]},
                         "1.0 and 1 aren't one run: JSON writes them apart")
        self.assertEqual(unpack(packed), points)
        self.assertEqual(json.loads(json.dumps(unpack(json.loads(json.dumps(packed))))), points)

    def test_long_gaps_split_short_ones_are_nulls(self):
        T = self.T
        points = pts((T, 1), (T + 20, 2), (T + 100, 3), (T + 120, 4), (T + 140, 5), (T + 300, 6), (T + 320, 7))
        self.assertEqual(pack_compact(points), {"s": 20, "g": [[T, [1, 2, None, None, None, 3, 4, 5]],
                                                                [T + 300, [6, 7]]]})

    def test_lists_stay_lists(self):
        T = self.T
        for points in ([], pts((T, 1), (T + 20, 2)), pts((T, 1), (T + 0.5, 2), (T + 1, 3)),
                       pts((T, 1), (T + 40, 2), (T + 20, 3)), pts((T, 1), (T, 2), (T + 1, 3)),
                       pts((T, [1]), (T + 20, 2), (T + 40, 3)), pts((T, 1), (T + 7, 2), (T + 30, 3), (T + 41, 4))):
            self.assertEqual(pack_compact(points), points)
        self.assertEqual(pack_compact(None), [])

    def test_round_trips(self):
        rng = random.Random(13)
        for _ in range(500):
            t = self.T
            points = []
            for _ in range(rng.randrange(0, 40)):
                t += rng.choice([20, 20, 20, 40, 60, 100, 10, 7])
                points.append([t, rng.choice([0, 0, 0, 1, 1.5, 300, 300])])
            packed = json.loads(json.dumps(pack_compact(points)))
            self.assertEqual(unpack(packed), points)

    def test_a_history_with_one_odd_point_still_packs(self):
        # The bot's hour-long histories had one point 6 s off their 24 s grid,
        # which left every graph unpacked in protocol 3.
        T = self.T
        points = [[T + 24 * k, 1000 + k % 7] for k in range(149)] + [[T + 24 * 148 + 6, 5]]
        self.assertIsInstance(pack(points), list)
        packed = pack_compact(points)
        self.assertLess(len(json.dumps(packed)), len(json.dumps(points)) / 2)
        self.assertEqual(unpack(packed), points)

    def test_change_forms(self):
        T = self.T
        old = pts((T, 1), (T + 20, 2), (T + 40, 2))
        cases = [
            (pts((T, 1), (T + 20, 2), (T + 40, 2), (T + 60, 3)), [[T + 60, 3]]),
            (pts((T, 1), (T + 20, 2), (T + 40, 2), (T + 60, 2)), T + 60),
            (pts((T, 1), (T + 20, 2), (T + 40, 2), (T + 60, 2.0)), [[T + 60, 2.0]]),
            (pts((T, 1), (T + 20, 2), (T + 40, 5), (T + 60, 5), (T + 80, 5)), {"t": T + 40, "s": 20, "v": [[5, 3]]}),
            (pts((T, 1), (T + 40, 2)), [T + 20, [[T + 40, 2]]]),
            (pts((T, 1), (T + 20, 2)), [T + 40, []]),
            ([], [None, []]),
        ]
        for new, want in cases:
            change = compact_change(old, series_change(old, new), -math.inf)
            self.assertEqual(change, want, new)
            self.assertEqual(apply_change(old, json.loads(json.dumps(change))), new)
        new = pts((T + 60, 1), (T + 80, 1))
        self.assertEqual(compact_change([], series_change([], new)), [[T + 60, 1], [T + 80, 1]], "a new graph")
        self.assertEqual(compact_change(None, [None, pts((T + 60, 1))]), [[T + 60, 1]])

    def test_extend_needs_a_point_the_viewer_has(self):
        T = self.T
        old = pts((T, 2), (T + 20, 2))
        new = pts((T + 20, 2), (T + 40, 2))
        # The viewer drops T (before `since`) but keeps T + 20, which the extension copies.
        self.assertEqual(compact_change(old, series_change(old, new, T + 10), T + 10), T + 40)
        self.assertEqual(apply_change(old, T + 40, T + 10), new)
        # With nothing before the new point from `since` on, it goes as points.
        self.assertEqual(compact_change(old, [T + 40, pts((T + 40, 2))], T + 30), [[T + 40, 2]])
        self.assertEqual(apply_change([], T + 40), [], "no point to extend: nothing")

    def protocols(self, fn, *args):
        return fn(*args, proto=SLIM_PROTOCOL), fn(*args, proto=COMPACT_PROTOCOL)

    def test_only_protocol_4_reads_it(self):
        T = T0
        exp = [[T + 20 * k, 5] for k in range(10)]
        old = payload([row("amy", exp=exp, state=exp)])
        new = payload([row("amy", exp=exp + [[T + 200, 5]], state=exp + [[T + 200, 6]])])
        slim, compact = self.protocols(ws_snapshot, new)
        self.assertEqual(slim["rows"][0]["series"]["exp"], {"t": T, "s": 20, "v": [5] * 11})
        self.assertEqual(compact["rows"][0]["series"]["exp"], {"t": T, "s": 20, "v": [[5, 11]]})
        slim, compact = self.protocols(payload_delta, old, new)
        self.assertEqual(slim["rows"]["amy"]["series_delta"],
                         {"exp": [T + 200, [[T + 200, 5]]], "state": [T + 200, [[T + 200, 6]]]})
        self.assertEqual(compact["rows"]["amy"]["series_delta"], {"exp": T + 200, "state": [[T + 200, 6]]})
        self.assertEqual(ws_snapshot(new), ws_snapshot(new, SLIM_PROTOCOL), "protocol 3 by default")

    def test_town_graphs_and_histories(self):
        T = T0
        hist = {"v": 2, "range": 3600, "step": 24, "at": AT}
        old = {**hist, "rows": {"amy": {"level": [[T + 24 * k, 9] for k in range(5)]}},
               "town_graphs": {"events": [[T + 24 * k, 0] for k in range(5)]}}
        new = {**hist, "rows": {"amy": {"level": [[T + 24 * k, 9] for k in range(6)]}},
               "town_graphs": {"events": [[T + 24 * k, 0] for k in range(5)] + [[T + 120, 2]]}}
        compact = ws_history(new, COMPACT_PROTOCOL)
        self.assertEqual(compact["rows"]["amy"]["level"], {"t": T, "s": 24, "v": [[9, 6]]})
        self.assertEqual(compact["town_graphs"]["events"], {"t": T, "s": 24, "v": [[0, 5], 2]})
        d = history_delta(old, new, COMPACT_PROTOCOL)
        self.assertEqual(d["rows"], {"amy": {"level": T + 120}})
        self.assertEqual(d["town_graphs_delta"], {"events": [[T + 120, 2]]})
        self.assertEqual(history_delta(old, new, SLIM_PROTOCOL)["rows"], {"amy": {"level": [T + 120, [[T + 120, 9]]]}})

    def test_applying_protocol_4_deltas_gives_the_new_payload(self):
        rng = random.Random(21)
        names = ["amy", "bob", "cat", "dan"]

        def random_payload(at_s):
            rows = []
            for name in names:
                if rng.random() < 0.2:
                    continue
                r = row(name)
                start = at_s - 600 - rng.choice([0, 10, 20])  # Sometimes off the grid
                r["series"] = {
                    "exp": [[t, rng.choice([1, 1, 1, 2])] for t in range(start, at_s, 20) if rng.random() > 0.1],
                    "dps": [[t, rng.choice([0, 0, 5])] for t in range(start - start % 20, at_s, 20)],
                    "hps": [],
                }
                rows.append(r)
            return payload(rows, at=datetime.fromtimestamp(at_s, timezone.utc).isoformat())

        at_s = 1_800_000_000
        old = random_payload(at_s)
        wire = unpacked(ws_snapshot(old, COMPACT_PROTOCOL))
        for _ in range(200):
            at_s += rng.choice([10, 20])
            new = random_payload(at_s) if rng.random() < 0.3 else self.step(old, at_s, rng)
            d = json.loads(json.dumps(payload_delta(old, new, COMPACT_PROTOCOL)))
            wire = apply_delta(wire, d, at_s - 630)
            self.assertEqual(restore4(wire), restore4(unpacked(ws_snapshot(new, COMPACT_PROTOCOL))))
            self.assertEqual(restore4(wire), restore(unpacked(ws_snapshot(new))), "the same payload as protocol 3")
            old = new

    @staticmethod
    def step(old, at_s, rng):
        """`old` a step later: each graph gets a point, mostly its last value again."""
        new = copy.deepcopy(old)
        new["at"] = datetime.fromtimestamp(at_s, timezone.utc).isoformat()
        for r in new["rows"]:
            for kind, points in r["series"].items():
                if points:
                    last = points[-1][1]
                    points.append([at_s - at_s % 20, last if rng.random() < 0.8 else last + 1])
                    # As the bot sends it: one point a time, none before the window.
                    r["series"][kind] = [p for p in dict((p[0], p) for p in points).values() if p[0] >= at_s - 630]
        return new


AT = "2027-01-15T08:00:00.123456+00:00"  # 1800000000.123456
T0 = 1_800_000_000 - 600  # Inside the window of a payload at AT


def payload(rows, v=2, **over):
    return {"v": v, "status": "ok", "town": "town1", "at": AT, "count": len(rows),
            "header": {"boosts": "none"}, "columns": [{"id": "name"}], "skills": ["Attack", "Mining"],
            "rows": rows, **over}


def row(name, exp=(), dps=(), hps=(), cells=None, coins=0, state=()):
    lowered = name.lower()
    return {
        "name": name,
        "cells": cells or {"name": name, "coins": str(coins), "graph": "⣀⣤", "dpsgraph": "⣀", "hpsgraph": ""},
        "keys": {"name": lowered, "coins": [-coins, lowered], "exprate": [-1, lowered],
                 "graph": [-1, lowered], "dps": [0, lowered], "dpsgraph": [0, lowered],
                 "island": [[0, "Kyo", 0], lowered]},
        "groups": {"island": "Kyo"},
        "group_keys": {"island": [0, "Kyo"]},
        "filters": {"island": "Kyo", "status": "none"},
        "level": 3,
        "series": {"exp": [list(p) for p in exp], "dps": [list(p) for p in dps], "hps": [list(p) for p in hps],
                   "state": [list(p) for p in state]},
        "action": "",
        "notes": "",
        "skills": [[10, 12, 5], [20, 20, 9]],
    }


# What players.js does with what it's sent, to check that it ends up with the payload.

def restore(slim):
    """The payload players.js shows from a slim one: graphs unpacked, sort keys back."""
    meta = slim.get("slim") or {}
    rows = []
    for r in slim["rows"]:
        r = copy.deepcopy(r)
        name = r["name"].lower()
        keys = r.get("keys", {})
        for k in meta.get("ties", []):
            keys[k] = keys[k] + [name]
        for k in meta.get("names", []):
            keys[k] = name
        for a, b in meta.get("alias", {}).items():
            keys[a] = keys[b]
        r["series"] = {kind: unpack(p) for kind, p in (r.get("series") or {}).items()}
        rows.append(r)
    return {**{k: v for k, v in slim.items() if k != "slim"}, "rows": rows}


def apply_delta(wire, d, min_t):
    """`players.js`'s applyDelta, on a slim payload with its graphs unpacked."""
    before = {r["name"]: r for r in wire["rows"]}
    names = d["order"] if "order" in d else [r["name"] for r in wire["rows"]]
    rows = []
    for name in names:
        prev = before.get(name)
        patch = d["rows"].get(name, {})
        r = copy.deepcopy(prev) if prev else {"name": name}
        for k, v in patch.items():
            if k == "series_delta":
                continue
            if prev and k in ("cells", "keys", "groups", "group_keys", "filters") and isinstance(v, dict):
                r[k] = {**prev[k], **v}
            elif prev and k == "skills" and isinstance(v, dict):
                skills = list(prev["skills"])
                for i, s in v.items():
                    skills[int(i)] = s
                r[k] = skills
            else:
                r[k] = v
        had = (prev or {}).get("series") or {}
        changes = patch.get("series_delta", {})
        r["series"] = {kind: apply_change(had.get(kind), changes.get(kind), min_t) for kind in ("exp", "dps", "hps")}
        rows.append(r)
    out = {k: v for k, v in d.items() if k not in ("rows", "order", "same")}
    for k in d.get("same", []):
        out[k] = wire[k]
    out["rows"] = rows
    return out


def unpacked(slim):
    """A slim payload as players.js keeps it: graphs as points, every kind."""
    out = copy.deepcopy(slim)
    for r in out["rows"]:
        r["series"] = {kind: unpack((r.get("series") or {}).get(kind)) for kind in ("exp", "dps", "hps")}
    return out


def shown(p):
    """A payload as the page uses it: no braille cells, no all-zero DPS or HPS graphs."""
    p = copy.deepcopy(p)
    for r in p["rows"]:
        for cell in ("graph", "dpsgraph", "hpsgraph"):
            r["cells"].pop(cell, None)
        series = r.get("series") or {}
        r["series"] = {k: v for k, v in series.items()
                       if v and not (k in ("dps", "hps") and all(x[1] == 0 for x in v))}
    return p


class Snapshot(unittest.TestCase):
    def test_slim_snapshot_restores_to_the_payload(self):
        p = payload([row("Amy", exp=pts((T0, 1), (T0 + 20, 2), (T0 + 40, 3)), dps=pts((T0, 0), (T0 + 20, 0))),
                     row("bob", hps=pts((T0, 5)), coins=7)])
        before = copy.deepcopy(p)
        slim = ws_snapshot(p)
        self.assertEqual(p, before, "the bot's payload isn't changed (the page without JavaScript uses it)")
        amy = slim["rows"][0]
        self.assertNotIn("graph", amy["cells"])
        self.assertNotIn("dpsgraph", amy["cells"])
        self.assertEqual(amy["series"], {"exp": {"t": T0, "s": 20, "v": [1, 2, 3]}}, "all-zero DPS dropped")
        self.assertEqual(slim["rows"][1]["series"], {"hps": [[T0, 5]]})
        self.assertEqual(amy["keys"]["coins"], [0], "the name tiebreak goes")
        self.assertNotIn("name", amy["keys"])
        self.assertNotIn("graph", amy["keys"])
        self.assertEqual(slim["slim"]["alias"], {"graph": "exprate", "dpsgraph": "dps"})
        self.assertIn("coins", slim["slim"]["ties"])
        self.assertIn("island", slim["slim"]["ties"])
        self.assertEqual(amy["keys"]["island"], [[0, "Kyo", 0]])
        self.assertEqual(restore(slim), shown(p))
        self.assertLess(len(json.dumps(slim)), len(json.dumps(p)))

    def test_the_new_graphs(self):
        amy = row("Amy")
        amy["cells"].update(coingraph="⣀", killgraph="⣀", restgraph="⣀", levelgraph="⣀")
        amy["series"].update(coins=pts((T0, 0), (T0 + 20, 0)), kills=pts((T0, 0)), rest=pts((T0, 0)),
                             level=pts((T0, 0), (T0 + 20, 900), (T0 + 40, 901)))
        bob = row("bob")
        bob["series"].update(coins=pts((T0, 60)))
        slim = ws_snapshot(payload([amy, bob]))
        self.assertEqual(slim["rows"][0]["series"], {"level": {"t": T0, "s": 20, "v": [0, 900, 901]}},
                         "all-zero coins, kills and rested time dropped; levels kept")
        self.assertEqual(slim["rows"][1]["series"], {"coins": [[T0, 60]]})
        for cell in ("coingraph", "killgraph", "restgraph", "levelgraph"):
            self.assertNotIn(cell, slim["rows"][0]["cells"])

        later = payload([copy.deepcopy(amy), bob])
        later["rows"][0]["series"]["level"].append([T0 + 60, 902])
        delta = payload_delta(payload([amy, bob]), later)
        self.assertEqual(delta["rows"], {"Amy": {"series_delta": {"level": [T0 + 60, [[T0 + 60, 902]]]}}})

    def test_town_graphs(self):
        town = {"players": pts((T0, 3), (T0 + 20, 4), (T0 + 40, 4)), "events": pts((T0, 0)), "exp": []}
        slim = ws_snapshot(payload([row("amy")], town_graphs=town))
        self.assertEqual(slim["town"], "town1", "the town's name stays")
        self.assertEqual(slim["town_graphs"], {"players": {"t": T0, "s": 20, "v": [3, 4, 4]},
                                               "events": [[T0, 0]]}, "packed, empty ones left out")

        later = copy.deepcopy(town)
        later["players"].append([T0 + 60, 5])
        later["skill:mining"] = pts((T0 + 60, 100))
        del later["events"]
        delta = payload_delta(payload([row("amy")], town_graphs=town), payload([row("amy")], town_graphs=later))
        self.assertNotIn("town_graphs", delta)
        self.assertEqual(delta["town_graphs_delta"], {
            "players": [T0 + 60, [[T0 + 60, 5]]],
            "skill:mining": [None, [[T0 + 60, 100]]],
            "events": [None, []],
        })
        same = payload_delta(payload([row("amy")], town_graphs=town), payload([row("amy")], town_graphs=town))
        self.assertNotIn("town_graphs_delta", same, "nothing changed")
        self.assertNotIn("town_graphs", legacy_payload_delta(payload([row("amy")], town_graphs=town),
                                                             payload([row("amy")], town_graphs=later)),
                         "the legacy pages don't draw them")

    def test_ties_only_when_every_row_has_them(self):
        a, b = row("amy"), row("bob")
        b["keys"]["coins"] = [0, "zzz"]
        slim = ws_snapshot(payload([a, b]))
        self.assertNotIn("coins", slim["slim"]["ties"])
        self.assertEqual(restore(slim), shown(payload([a, b])))

    def test_non_ascii_names_keep_their_keys(self):
        slim = ws_snapshot(payload([row("İlker"), row("amy")]))
        self.assertEqual(slim["slim"], {"alias": {}, "ties": [], "names": []})
        self.assertEqual(slim["rows"][0]["keys"]["coins"], [0, "i̇lker"])

    def test_old_and_empty_payloads(self):
        old = payload([row("amy")], v=1)
        self.assertIs(ws_snapshot(old), old)
        self.assertIsNone(ws_snapshot(None))
        offline = {"v": 2, "status": "offline", "at": None, "header": {}, "count": 0, "columns": [], "rows": []}
        self.assertEqual(ws_snapshot(offline)["rows"], [])


class PayloadDelta(unittest.TestCase):
    def test_only_what_changed(self):
        # The window starts at T + 10: T has aged out.
        T = 1_800_000_000 - 640
        old = payload([row("amy", exp=[(T, 1), (T + 20, 2)]), row("dan", dps=[(T + 20, 5)]),
                       row("eve", coins=3)])
        new = payload([row("amy", exp=[(T + 20, 2), (T + 40, 3)]),
                       row("dan", dps=[(T + 20, 5)], coins=9),
                       row("eve", coins=3),
                       row("zed", hps=[(T + 40, 7)])])
        d = payload_delta(old, new)
        self.assertEqual(d["rows"]["amy"], {"series_delta": {"exp": [T + 40, [[T + 40, 3]]]}})
        self.assertEqual(d["rows"]["dan"], {"cells": {"coins": "9"}, "keys": {"coins": [-9]}})
        self.assertNotIn("eve", d["rows"], "unchanged rows aren't sent")
        zed = d["rows"]["zed"]
        self.assertEqual(zed["series_delta"], {"hps": [None, [[T + 40, 7]]]})
        self.assertEqual(zed["level"], 3, "a new row comes whole")
        self.assertEqual(d["order"], ["amy", "dan", "eve", "zed"])
        self.assertEqual(d["same"], ["header", "columns", "skills", "slim"])
        self.assertNotIn("header", d)
        self.assertEqual((d["count"], d["at"], d["status"]), (4, AT, "ok"))

    def test_states_are_a_graph(self):
        T = 1_800_000_000 - 640
        old = payload([row("amy", state=[(T + 20, 7), (T + 40, 7)])])
        new = payload([row("amy", state=[(T + 20, 7), (T + 40, 7), (T + 60, 8192)])])
        d = payload_delta(old, new)
        self.assertEqual(d["rows"]["amy"], {"series_delta": {"state": [T + 60, [[T + 60, 8192]]]}})
        self.assertEqual(ws_snapshot(new)["rows"][0]["series"]["state"], {"t": T + 20, "s": 20, "v": [7, 7, 8192]})
        self.assertIsNone(payload_delta(new, new)["rows"].get("amy"), "unchanged states send nothing")

    def test_order_header_and_skills(self):
        old = payload([row("amy"), row("bob")])
        new = payload([row("amy"), row("bob")], header={"boosts": "Mining 20%"})
        new["rows"][1]["skills"] = [[10, 12, 5], [21, 21, 0]]
        d = payload_delta(old, new)
        self.assertNotIn("order", d, "the same players in the same order")
        self.assertEqual(d["header"], {"boosts": "Mining 20%"})
        self.assertNotIn("header", d["same"])
        self.assertEqual(d["rows"], {"bob": {"skills": {"1": [21, 21, 0]}}})
        gone = payload_delta(old, payload([row("bob")]))
        self.assertEqual((gone["order"], gone["rows"]), (["bob"], {}))

    def test_a_field_that_went_goes_whole(self):
        old = payload([row("amy")])
        new = payload([row("amy")])
        del new["rows"][0]["cells"]["coins"]
        self.assertIsNone(payload_delta(old, new))
        new = payload([row("amy")])
        del new["rows"][0]["notes"]
        self.assertIsNone(payload_delta(old, new))
        self.assertIsNone(payload_delta(old, payload([row("amy"), row("amy")])), "two rows of one name")

    def test_old_versions_go_whole(self):
        self.assertIsNone(payload_delta(payload([], v=1), payload([])))
        self.assertIsNone(payload_delta(payload([]), payload([], v=1)))
        self.assertIsNone(payload_delta(None, payload([])))
        self.assertIsNone(payload_delta(payload([]), {"v": 2, "status": "offline"}))
        self.assertIsNone(payload_delta(payload([]), {"v": 2, "at": None, "rows": []}))

    def test_applying_gives_the_new_payload(self):
        rng = random.Random(5)
        names = ["amy", "bob", "cat", "dan", "eve", "fay"]

        def random_payload(at_s):
            rows = []
            for name in names:
                if rng.random() < 0.2:
                    continue
                r = row(name, coins=rng.choice([1, 2, 3]))
                start = at_s - 600 - rng.choice([0, 20])  # Inside the window (630 s)
                r["series"] = {
                    "exp": [[t, rng.choice([1, 2])] for t in range(start, at_s, 20) if rng.random() > 0.1],
                    "dps": [[t, rng.choice([0, 0, 5])] for t in range(start, at_s, 20)],
                    "hps": [],
                }
                r["skills"][rng.randrange(2)] = [rng.randrange(5), 7, 0]
                r["action"] = rng.choice(["", "x"])
                rows.append(r)
            when = datetime.fromtimestamp(at_s, timezone.utc)
            return payload(rows, at=when.isoformat(), header={"boosts": rng.choice(["a", "b"])})

        at_s = 1_800_000_000
        old = random_payload(at_s)
        wire = unpacked(ws_snapshot(old))
        for _ in range(200):
            at_s += 15
            new = random_payload(at_s)
            d = payload_delta(old, new)
            self.assertIsNotNone(d)
            d = json.loads(json.dumps(d))  # Over the wire: skills indexes become strings
            wire = apply_delta(wire, d, at_s - 630)
            self.assertEqual(restore(wire), restore(unpacked(ws_snapshot(new))))
            old = new

    def test_a_delta_is_small(self):
        # 200 players, a few values and one graph point each changed.
        T = 1_800_000_000

        def big(at_s, bump):
            rows = []
            for i in range(200):
                r = row(f"player{i:03}", coins=i + bump)
                r["series"] = {"exp": [[t, 1000 + i + (t // 20) % 3] for t in range(at_s - 620, at_s, 20)],
                               "dps": [[t, 0] for t in range(at_s - 620, at_s, 20)], "hps": []}
                rows.append(r)
            return payload(rows, at=datetime.fromtimestamp(at_s, timezone.utc).isoformat())

        old, new = big(T, 0), big(T + 20, 1)
        whole = len(json.dumps(new, separators=(",", ":")))
        delta = len(json.dumps(payload_delta(old, new), separators=(",", ":")))
        legacy = len(json.dumps(legacy_payload_delta(old, new), separators=(",", ":")))
        self.assertLess(delta, legacy / 3, (delta, legacy, whole))


class HistoryDelta(unittest.TestCase):
    def hist(self, rows, at=AT):
        return {"v": 2, "range": 3600, "step": 24, "at": at, "rows": rows}

    def test_slim_history(self):
        T = T0
        h = self.hist({"amy": {"exp": pts((T, 1), (T + 24, 2), (T + 72, 4)), "dps": pts((T, 0)), "hps": []},
                       "bob": {"exp": [], "dps": pts((T, 3)), "hps": pts((T, 0))}})
        slim = ws_history(h)
        self.assertEqual(slim["rows"], {"amy": {"exp": {"t": T, "s": 24, "v": [1, 2, None, 4]}},
                                        "bob": {"dps": [[T, 3]]}})
        old = {"range": 3600, "rows": {"x": {}}}
        self.assertIs(ws_history(old), old, "an old history goes as it is")

    def test_town_graphs(self):
        T = T0
        old = {**self.hist({"amy": {}}), "town_graphs": {"exp": pts((T, 1), (T + 24, 2), (T + 48, 3))}}
        self.assertEqual(ws_history(old)["town_graphs"], {"exp": {"t": T, "s": 24, "v": [1, 2, 3]}})
        new = {**self.hist({"amy": {}}), "town_graphs": {"exp": pts((T, 1), (T + 24, 2), (T + 48, 5))}}
        d = history_delta(old, new)
        self.assertNotIn("town_graphs", d)
        self.assertEqual(d["town_graphs_delta"], {"exp": [T + 48, [[T + 48, 5]]]})
        self.assertNotIn("town_graphs", legacy_history_delta(old, new))

    def test_only_changed_players_and_the_gone(self):
        T = T0
        old = self.hist({"amy": {"exp": [[T, 1]]}, "gone": {"exp": [[T, 1]]}, "same": {"exp": [[T, 4]]}})
        new = self.hist({"amy": {"exp": [[T, 1], [T + 24, 2]]}, "new": {"dps": [[T + 24, 3]]},
                         "same": {"exp": [[T, 4]]}, "idle": {"dps": [[T, 0]], "hps": [[T, 0]]}})
        d = history_delta(old, new)
        self.assertEqual(d["rows"], {"amy": {"exp": [T + 24, [[T + 24, 2]]]}, "new": {"dps": [None, [[T + 24, 3]]]}})
        self.assertEqual(d["gone"], ["gone"])
        self.assertEqual((d["range"], d["step"]), (3600, 24))

    def test_applying_gives_the_new_history(self):
        rng = random.Random(9)
        at_s = 1_800_000_000

        def random_history(at_s):
            rows = {}
            for name in ("amy", "bob", "cat"):
                if rng.random() < 0.2:
                    continue
                start = at_s - 3600 - 24 * rng.randrange(3)
                rows[name] = {"exp": [[t, rng.choice([1, 2])] for t in range(start, at_s, 24) if rng.random() > 0.1],
                              "dps": [[t, rng.choice([0, 0, 0, 5])] for t in range(start, at_s, 24)],
                              "hps": []}
            return self.hist(rows, datetime.fromtimestamp(at_s, timezone.utc).isoformat())

        def view(h):
            return {name: {k: unpack(v) for k, v in s.items() if unpack(v)} for name, s in h["rows"].items()
                    if any(unpack(v) for v in s.values())}

        old = random_history(at_s)
        have = {name: {k: unpack(v) for k, v in s.items()} for name, s in ws_history(old)["rows"].items()}
        for _ in range(100):
            at_s += 60
            new = random_history(at_s)
            d = json.loads(json.dumps(history_delta(old, new)))
            min_t = at_s - 3600 - 30
            names = [n for n in have if n not in d["gone"]] + [n for n in d["rows"] if n not in have]
            have = {n: {k: apply_change((have.get(n) or {}).get(k), d["rows"].get(n, {}).get(k), min_t)
                        for k in ("exp", "dps", "hps")} for n in names}
            want = view(ws_history(new))
            got = {n: {k: v for k, v in s.items() if v} for n, s in have.items() if any(s.values())}
            self.assertEqual(got, {n: {k: [p for p in v if p[0] >= min_t] for k, v in s.items()}
                                   for n, s in want.items()})
            old = new

    def test_another_range_or_version_goes_whole(self):
        a = self.hist({})
        for fn in (history_delta, legacy_history_delta):
            self.assertIsNone(fn(a, {**a, "range": 1800}))
            self.assertIsNone(fn(a, {**a, "step": 12}))
            self.assertIsNone(fn({**a, "v": 1}, a))

    def test_legacy_lists_every_player(self):
        T = T0
        old = self.hist({"amy": {"exp": [[T, 1]]}, "gone": {"exp": [[T, 1]]}})
        new = self.hist({"amy": {"exp": [[T, 1], [T + 24, 2]]}, "new": {"dps": [[T + 24, 3]]}})
        d = legacy_history_delta(old, new)
        self.assertEqual(d["rows"], {"amy": {"exp": [T + 24, [[T + 24, 2]]]}, "new": {"dps": [None, [[T + 24, 3]]]}})


class LegacyPayloadDelta(unittest.TestCase):
    def test_every_row_whole_but_its_graphs(self):
        T = 1_800_000_000 - 640
        old = payload([row("amy", exp=[(T, 1), (T + 20, 2)]), row("dan", dps=[(T + 20, 5)])])
        new = payload([row("amy", exp=[(T + 20, 2), (T + 40, 3)]), row("dan", dps=[(T + 20, 5)], coins=4)])
        d = legacy_payload_delta(old, new)
        rows = {r["name"]: r for r in d["rows"]}
        self.assertEqual(rows["amy"]["series_delta"], {"exp": [T + 40, [[T + 40, 3]]]})
        self.assertEqual(rows["dan"]["series_delta"], {})
        self.assertEqual(rows["dan"]["cells"]["coins"], "4")
        self.assertTrue(all("series" not in r for r in d["rows"]))


def _fresh(rows, **over):
    return payload(rows, at=datetime.now(timezone.utc).isoformat(), **over)


def _decode(frame):
    message = json.loads(frame)
    return message["type"], message.get("data", {})


class HubFrames(unittest.TestCase):
    def setUp(self):
        self.store = PushStore()
        self.hub = PlayerHub(self.store)
        self.hub.start()
        self.store.begin_sync()
        self.store.put(TOWNS_TOPIC, "all", ["town1"])
        self.store.put(TOPIC, "town1", _fresh([row("amy"), row("bob")]))
        self.store.synced()

    def drain(self, q):
        out = []
        while not q.empty():
            item = q.get_nowait()
            out.append(_decode(item) if isinstance(item, str) else item)
        return out

    def test_one_encoding_for_every_viewer_of_a_format(self):
        a = self.hub.subscribe("town1", proto=3)
        b = self.hub.subscribe("town1", proto=3)
        old = self.hub.subscribe("town1")
        self.store.put(TOPIC, "town1", _fresh([row("amy", coins=5), row("bob")]))
        fa, fb, fo = a.get_nowait(), b.get_nowait(), old.get_nowait()
        self.assertIs(fa, fb, "encoded once")
        kind, data = _decode(fa)
        self.assertEqual(kind, "delta")
        self.assertEqual(data["payload"]["rows"], {"amy": {"cells": {"coins": "5"}, "keys": {"coins": [-5]}}})
        kind, data = _decode(fo)
        self.assertEqual(kind, "delta")
        self.assertIsInstance(data["payload"]["rows"], list, "a page from before gets the legacy format")

    def test_each_protocol_gets_its_own_format(self):
        self.assertEqual([wire_format(p) for p in (1, 2, 3, 4, 9)], [1, 1, 3, 4, LATEST_PROTOCOL])
        three = self.hub.subscribe("town1", proto=3)
        four = self.hub.subscribe("town1", proto=4)
        newer = self.hub.subscribe("town1", proto=LATEST_PROTOCOL + 1)
        self.store.put(TOPIC, "town1", _fresh([row("amy", coins=5), row("bob")]))
        f3, f4, fn = three.get_nowait(), four.get_nowait(), newer.get_nowait()
        self.assertIs(f4, fn, "a newer page reads the newest format")
        self.assertIsNot(f3, f4)
        for frame in (f3, f4):
            kind, data = _decode(frame)
            self.assertEqual(kind, "delta")
            self.assertIn("amy", data["payload"]["rows"])

    def test_status_only_when_it_changes(self):
        q = self.hub.subscribe("town1", proto=3)
        self.store.put(TOPIC, "town1", _fresh([row("amy")]))
        self.assertEqual([k for k, _ in self.drain(q)], ["delta"])
        self.store.put(TOPIC, "town1", _fresh([row("amy")], status="offline", reason="Restarting."))
        self.assertEqual(self.drain(q)[1], ("status", {"state": "offline", "reason": "Restarting."}))
        self.store.disconnected()
        self.assertEqual(self.drain(q), [("status", {"state": "disconnected", "reason": "Bot is offline."})])

    def test_a_page_with_the_latest_payload_isnt_sent_it(self):
        self.hub.payload("town1")
        seq = self.hub.snapshot_seq("town1")
        self.assertIsNone(self.hub.snapshot_frame("town1", seq, proto=3))
        kind, data = _decode(self.hub.snapshot_frame("town1", seq, proto=1))
        self.assertEqual(kind, "snapshot", "a page from before always gets it")
        self.store.put(TOPIC, "town1", _fresh([row("amy", coins=8), row("bob")]))
        kind, data = _decode(self.hub.snapshot_frame("town1", seq, proto=3))
        self.assertEqual((kind, data["base"], data["seq"]), ("delta", seq, self.hub.snapshot_seq("town1")))
        kind, data = _decode(self.hub.snapshot_frame("town1", seq - 1, proto=3))
        self.assertEqual(kind, "snapshot")
        self.assertEqual(data["payload"]["slim"]["alias"]["graph"], "exprate")
        self.assertGreater(seq, 1_600_000_000_000, "numbers go on from the last site's")

    def test_set_range_queues_the_history(self):
        now = datetime.now(timezone.utc)
        self.store.put(HISTORY_TOPIC, "town1@3600", {"v": 2, "range": 3600, "step": 24, "at": now.isoformat(),
                                                      "rows": {"amy": {"exp": pts((T0, 1)), "dps": pts((T0, 0))}}})
        q = self.hub.subscribe("town1", proto=3)
        self.hub.set_range("town1", q, 3600)
        (kind, data), = self.drain(q)
        self.assertEqual(kind, "history")
        self.assertEqual(data["payload"]["rows"], {"amy": {"exp": [[T0, 1]]}})
        self.assertNotIn("stale", data)
        self.store.put(HISTORY_TOPIC, "town1@3600", {"v": 2, "range": 3600, "step": 24, "at": now.isoformat(),
                                                      "rows": {"amy": {"exp": pts((T0, 1), (T0 + 24, 2))}}})
        (kind, delta), = self.drain(q)
        self.assertEqual((kind, delta["base"]), ("history_delta", data["seq"]))

    def test_the_town_graphs_have_a_range_of_their_own(self):
        now = datetime.now(timezone.utc).isoformat()

        def hist(range_s, points):
            return {"v": 2, "range": range_s, "step": 24, "at": now,
                    "rows": {"amy": {"exp": pts(*points)}}, "town_graphs": {"exp": pts(*points)}}
        self.store.put(HISTORY_TOPIC, "town1@3600", hist(3600, [(T0, 1)]))
        self.store.put(HISTORY_TOPIC, "town1@86400", hist(86400, [(T0, 2)]))
        q = self.hub.subscribe("town1", 3600, proto=3, town_range=86400)
        self.assertEqual(self.hub._history_keys(), {"town1@3600", "town1@86400"})
        first = [_decode(f)[1]["payload"] for f in self.hub.history_frames("town1", q)]
        self.assertEqual([(h["range"], h["rows"], "town_graphs" in h) for h in first],
                         [(3600, {"amy": {"exp": [[T0, 1]]}}, False), (86400, {}, True)],
                         "each range with only what the page uses")

        self.store.put(HISTORY_TOPIC, "town1@86400", hist(86400, [(T0, 2), (T0 + 24, 3)]))
        (kind, data), = self.drain(q)
        self.assertEqual(kind, "history_delta")
        self.assertEqual(data["payload"]["rows"], {})
        self.assertEqual(data["payload"]["town_graphs_delta"], {"exp": [T0 + 24, [[T0 + 24, 3]]]})

        self.hub.set_range("town1", q, 3600, "town")
        (kind, data), = self.drain(q)
        self.assertEqual(kind, "history")
        self.assertEqual(data["payload"]["rows"], {"amy": {"exp": [[T0, 1]]}}, "one range: both parts")
        self.assertIn("town_graphs", data["payload"])
        self.assertEqual(self.hub._history_keys(), {"town1@3600"})

        old = self.hub.subscribe("town1", 3600, proto=1, town_range=86400)
        self.assertEqual(self.hub._parts(old, 86400), (False, False), "older pages never get the town's")
        self.assertNotIn("town_graphs", _decode(self.hub.history_frames("town1", old)[0])[1]["payload"])

    def test_an_old_history_is_stale(self):
        old = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        self.store.put(HISTORY_TOPIC, "town1@3600", {"v": 2, "range": 3600, "step": 24, "at": old, "rows": {}})
        q = self.hub.subscribe("town1", 3600, proto=3)
        kind, data = _decode(self.hub.history_frame("town1", 3600, proto=3))
        self.assertTrue(data["stale"])
        self.assertTrue(q.empty())
        now = datetime.now(timezone.utc)
        self.assertFalse(history_stale({"at": (now - timedelta(seconds=100)).isoformat(), "step": 24}, now))
        self.assertTrue(history_stale({"at": (now - timedelta(seconds=130)).isoformat(), "step": 24}, now))
        self.assertFalse(history_stale({"at": (now - timedelta(seconds=1000)).isoformat(), "step": 576}, now))
        self.assertFalse(history_stale({"at": None}, now))


class HubReconnects(unittest.TestCase):
    """A reconnecting page passes the numbers of the histories it has
    (`history_frames`'s `have` and `town_have`) and is sent only what's newer."""

    def setUp(self):
        self.store = PushStore()
        self.hub = PlayerHub(self.store)
        self.now = 1000.0
        self.hub.clock = lambda: self.now
        self.hub.start()
        self.store.begin_sync()
        self.store.put(TOWNS_TOPIC, "all", ["town1"])
        self.store.put(TOPIC, "town1", _fresh([row("amy"), row("bob")]))
        self.store.synced()
        self.points = [(T0, 1)]

    def put(self, *points, key="town1@3600", age=0):
        """The bot's next history of `key`, with `points` more."""
        self.points += points
        at = (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()
        self.store.put(HISTORY_TOPIC, key, {
            "v": 2, "range": int(key.partition("@")[2]), "step": 24, "at": at,
            "rows": {"amy": {"exp": pts(*self.points)}}, "town_graphs": {"exp": pts(*self.points)}})

    def first(self, q, have=None, town_have=None):
        return [_decode(f) for f in self.hub.history_frames("town1", q, have, town_have)]

    def seq(self, q):
        (kind, data), = self.first(q)
        self.assertEqual(kind, "history")
        return data["seq"]

    def test_the_latest_isnt_sent_again(self):
        self.put()
        q = self.hub.subscribe("town1", 3600, proto=4)
        seq = self.seq(q)
        self.assertEqual(self.first(q, have=seq), [])
        self.assertEqual(self.first(q, have=seq + 1000)[0][0], "history", "a number it never sent")

    def test_one_behind_gets_the_delta_its_viewers_got(self):
        self.put()
        watching = self.hub.subscribe("town1", 3600, proto=4)
        seq = self.seq(watching)
        self.put((T0 + 24, 2))
        sent = watching.get_nowait()
        q = self.hub.subscribe("town1", 3600, proto=4)
        frames = self.hub.history_frames("town1", q, seq)
        self.assertEqual(len(frames), 1)
        self.assertIs(frames[0], sent, "encoded once")
        kind, data = _decode(frames[0])
        self.assertEqual((kind, data["base"]), ("history_delta", seq))
        self.assertEqual(set(data["payload"]["rows"]), {"amy"})

        # Two behind: the whole history.
        self.put((T0 + 48, 3))
        (kind, data), = self.first(q, have=seq)
        self.assertEqual(kind, "history")
        self.assertNotIn("stale", data)

    def test_without_numbers_as_before(self):
        self.put()
        q = self.hub.subscribe("town1", 3600, proto=4)
        seq = self.seq(q)
        self.assertEqual(self.first(q)[0][0], "history", "a page that passes none gets the whole")
        old = self.hub.subscribe("town1", 3600, proto=2)
        (kind, data), = self.first(old, have=seq)
        self.assertEqual(kind, "history", "a page from before the slim format always gets the whole")
        self.assertNotIn("town_graphs", data["payload"])

    def test_both_ranges_the_same(self):
        self.put()
        q = self.hub.subscribe("town1", 3600, proto=4, town_range=3600)
        seq = self.seq(q)
        self.assertEqual(self.first(q, seq, seq), [])
        for have, town_have in ((seq, None), (None, seq), (seq, seq - 1)):
            (kind, data), = self.first(q, have, town_have)
            self.assertEqual(kind, "history", "the page has another (or no) history for one of them")
            self.assertIn("town_graphs", data["payload"])
            self.assertIn("amy", data["payload"]["rows"])

        self.put((T0 + 24, 2))
        (kind, data), = self.first(q, seq, seq)
        self.assertEqual(kind, "history_delta")
        self.assertIn("amy", data["payload"]["rows"])
        self.assertIn("town_graphs_delta", data["payload"])

    def test_each_range_its_own_number(self):
        self.put()
        self.put(key="town1@86400")
        q = self.hub.subscribe("town1", 3600, proto=4, town_range=86400)
        (k1, players), (k2, town) = self.first(q)
        self.put((T0 + 24, 2))
        first = self.first(q, players["seq"], town["seq"])
        self.assertEqual([k for k, _ in first], ["history_delta"], "the town's range is current")
        self.assertEqual(first[0][1]["payload"]["range"], 3600)
        self.assertNotIn("town_graphs_delta", first[0][1]["payload"], "only the part the page uses")
        (kind, data), = self.first(q, town_have=town["seq"])
        self.assertEqual((kind, data["payload"]["range"]), ("history", 3600),
                         "the players' range whole, the town's not sent")

    def test_a_history_gone_stale_since_is_marked(self):
        self.put(age=600)
        q = self.hub.subscribe("town1", 3600, proto=4)
        (kind, data), = self.first(q)
        self.assertTrue(data["stale"])
        seq = data["seq"]
        self.assertEqual(self.first(q, have=seq), [("history_stale", {"range": 3600, "seq": seq})])

        # One behind a stale one: the delta (which would show it current) and the mark.
        self.put((T0 + 24, 2), age=600)
        first = self.first(q, have=seq)
        self.assertEqual([k for k, _ in first], ["history_delta", "history_stale"])
        self.assertEqual(first[1][1]["seq"], first[0][1]["seq"])

        # A fresh one isn't marked; the bot's next comes as a delta from it.
        latest = first[0][1]["seq"]
        self.put((T0 + 48, 3))
        (kind, data), = self.first(q, have=latest)
        self.assertEqual((kind, data["base"]), ("history_delta", latest))
        self.assertNotIn("stale", data)

    def test_kept_a_while_after_its_last_viewer(self):
        self.put()
        q = self.hub.subscribe("town1", 3600, proto=4)
        seq = self.seq(q)
        self.put((T0 + 24, 2))
        latest = _decode(q.get_nowait())[1]["seq"]
        self.hub.unsubscribe("town1", q)
        self.assertNotIn("town1@3600", self.hub._previous_history, "only the latest is kept")
        self.assertNotIn("town1@3600", self.hub._history_deltas)
        self.assertFalse([k for k in self.hub._json if k[1] == "town1@3600"])

        # A reconnect: the page has the latest.
        q = self.hub.subscribe("town1", 3600, proto=4)
        self.assertEqual(self.first(q, have=latest), [])
        self.hub.unsubscribe("town1", q)

        # The bot sent one more after the page left: a delta from the kept one.
        self.put((T0 + 48, 3))
        q = self.hub.subscribe("town1", 3600, proto=4)
        (kind, data), = self.first(q, have=latest)
        self.assertEqual((kind, data["base"]), ("history_delta", latest))
        self.assertEqual(self.first(q, have=seq)[0][0], "history")
        latest = data["seq"]
        self.hub.unsubscribe("town1", q)

        # Long gone: forgotten (at the bot's next push or a viewer's coming or
        # going), and numbered anew.
        self.now += 601
        self.put((T0 + 72, 4))
        self.assertNotIn("town1@3600", self.hub._latest_history)
        self.assertNotIn("town1@3600", self.hub._history_left)
        q = self.hub.subscribe("town1", 3600, proto=4)
        (kind, data), = self.first(q, have=latest)
        self.assertEqual(kind, "history")
        self.assertNotEqual(data["seq"], latest)

    def test_a_lone_viewer_back_after_its_town_went_unwatched_gets_a_delta(self):
        # The hub takes in a town's payloads only while it has viewers, so
        # the page that left last is at most one behind when it comes back.
        q = self.hub.subscribe("town1", proto=4)
        seq = self.hub.snapshot_seq("town1")
        self.hub.unsubscribe("town1", q)
        for coins in (1, 2, 3):
            self.store.put(TOPIC, "town1", _fresh([row("amy", coins=coins), row("bob")]))
        q = self.hub.subscribe("town1", proto=4)
        kind, data = _decode(self.hub.snapshot_frame("town1", seq, proto=4))
        self.assertEqual((kind, data["base"]), ("delta", seq))


class SendText(unittest.IsolatedAsyncioTestCase):
    async def test_queued_text_goes_as_it_is(self):
        from web.livesocket import LiveSocket

        class FakeWs:
            closed = False

            def __init__(self):
                self.sent = []

            async def send_str(self, text):
                self.sent.append(text)

            async def receive(self):
                await asyncio.sleep(10)

        ws = FakeWs()
        sock = LiveSocket(ws, ping_s=60, timeout_s=60)  # type: ignore[arg-type]
        q: asyncio.Queue = asyncio.Queue()
        q.put_nowait('{"type":"x"}')
        q.put_nowait(("y", {"a": 1}))
        q.put_nowait(None)
        self.assertTrue(await sock.pump(q))
        self.assertEqual(ws.sent, ['{"type":"x"}', '{"type":"y","data":{"a":1}}'])


# Protocol 4's rows: number sort keys and the training cell made on the page.

SKILL_NAMES = ["Attack", "Defense", "Strength", "Health", "Magic", "Ranged", "Healing", "Woodcutting", "Fishing",
               "Mining", "Crafting", "Cooking", "Farming", "Slayer", "Sailing", "Gathering", "Alchemy", "Taming"]
# Real rows from a 194-player town's recorded payload: each one's `skills`, `train` and the bot's cell.
REAL_TRAINING = [
    ([[639, 639, 472], [639, 639, 472], [639, 639, 472], [639, 639, 472], [1, 1, 0], [3, 3, 22], [1, 1, 0],
      [1, 1, 0], [1, 1, 0], [999, 999, 996], [999, 999, 996], [1, 1, 0], [1, 1, 0], [999, 999, 996],
      [21, 21, 686], [152, 152, 654], [999, 999, 996], [1, 1, 0]], [3, 0, 1, 2],
     "Health 639 (47.2%), Attack 639 (47.2%), Defense 639 (47.2%), Strength 639 (47.2%)"),
    ([[531, 531, 778], [908, 1089, 501], [809, 809, 481], [821, 821, 896], [515, 669, 761], [169, 182, 994],
      [596, 596, 895], [678, 678, 649], [24, 24, 252], [611, 696, 768], [899, 1276, 38], [691, 932, 811],
      [1, 1, 0], [999, 1108, 996], [73, 83, 985], [1, 1, 0], [778, 871, 125], [1, 1, 0]], [5, 3],
     "Ranged 169 [+13] (99.4%), Health 821 (89.6%)"),
    ([[38, 38, 230], [38, 38, 230], [38, 38, 619], [747, 747, 770], [936, 936, 673], [1, 1, 0], [86, 86, 561],
      [189, 189, 766], [1, 1, 0], [476, 476, 72], [1, 1, 0], [1, 1, 0], [1, 1, 0], [999, 999, 996],
      [558, 558, 853], [1, 1, 0], [1, 1, 0], [1, 1, 0]], [9],
     "Mining 476 (7.2%)"),
    ([[797, 1075, 442], [797, 868, 442], [797, 1004, 442], [818, 818, 6], [657, 880, 859], [520, 644, 426],
      [410, 557, 997], [730, 773, 844], [431, 448, 411], [593, 836, 439], [999, 999, 996], [407, 435, 662],
      [426, 485, 727], [555, 649, 73], [410, 500, 215], [5, 5, 788], [547, 547, 193], [1, 1, 0]], [3, 0, 1, 2],
     "Health 818 (0.6%), Attack 797 [+278] (44.2%), Defense 797 [+71] (44.2%), Strength 797 [+207] (44.2%)"),
    ([[999, 1828, 996], [999, 1388, 996], [999, 2157, 996], [999, 999, 996], [999, 2107, 996], [999, 1698, 996],
      [999, 1638, 996], [999, 1358, 996], [999, 1938, 996], [999, 1618, 996], [930, 1776, 568],
      [924, 1875, 365], [999, 1618, 996], [979, 1351, 747], [999, 1738, 996], [999, 1378, 996],
      [999, 1548, 996], [520, 520, 836]], [10],
     "Crafting 930 [+846] (56.8%)"),
    ([[330, 343, 670], [329, 329, 298], [329, 329, 298], [695, 695, 875], [866, 866, 923], [159, 170, 528],
      [5, 5, 891], [117, 117, 186], [62, 79, 327], [600, 600, 0], [670, 670, 592], [145, 175, 508], [1, 1, 0],
      [257, 257, 183], [999, 1368, 996], [123, 123, 29], [1, 1, 0], [1, 1, 0]], [14],
     "Sailing 999 [+369] (99.6%)"),
    ([[1, 1, 0]] * 18, [], ""),
]
# Number cells from the same payload, and others.
NUM_CELLS = ["1264", "10", "0", "1", "1,105", "24,160,295,050", "-15", "-550", "-1,234", "9.5", "3.0", "0.1",
             "26,114,845 exp/h", "0 exp/h", "", "1h0m-", "47.2%", "1,23", "12,3456", "abc", "1.", ".5", "1 2"]


def compact_row(name, coins=0, hp=10, rate=0, training="", skills=None, train=None):
    lowered = name.lower()
    out = row(name, coins=coins)
    out["cells"].update(hp=f"{hp:,}" if hp else "", exprate=f"{rate:,} exp/h", training=training)
    out["keys"].update(hp=[-hp, lowered], exprate=[-rate, lowered], graph=[-rate, lowered])
    out["skills"] = skills if skills is not None else [[10, 12, 5], [20, 20, 9]]
    if train is not None:
        out["train"] = train
    return out


def restore4(slim):
    """`players.js`'s expand on protocol 4: `restore`, plus the number keys and training cells."""
    slim = copy.deepcopy(slim)
    meta = slim.get("slim") or {}
    for r in slim["rows"]:
        for k in meta.get("num", []):
            n = cell_number(r["cells"][k])
            r["keys"][k] = [-n if n else 0]
        if "train" in r and "training" not in r["cells"]:
            text = training_cell(slim["skills"], r["skills"], r["train"])
            if text is not None:
                r["cells"]["training"] = text
    return restore(slim)


def run_page_helpers(cases):
    """`players.js`'s trainingCell, cellNumber and permilleText run in node on `cases`
    ({"training": [[names, skills, train]], "numbers": [...], "permille": [...]}), or None without node."""
    node = shutil.which("node")
    if node is None:
        return None
    src = (Path(__file__).resolve().parent.parent / "web" / "static" / "players.js").read_text(encoding="utf-8")
    parts = [
        re.search(r"function permilleText\(p\) \{.*?\n    \}\n", src, re.S),
        re.search(r"function trainingCell\(names, levels, train\) \{.*?\n    \}\n", src, re.S),
        re.search(r"var NUM_CELL = .*;\n", src),
        re.search(r"function cellNumber\(text\) \{.*?\n    \}\n", src, re.S),
    ]
    assert all(parts), "players.js has the helpers"
    script = "\n".join(m.group(0) for m in parts) + """
const cases = JSON.parse(require("fs").readFileSync(0, "utf8"));
process.stdout.write(JSON.stringify({
    training: cases.training.map(c => trainingCell(c[0], c[1], c[2])),
    numbers: cases.numbers.map(cellNumber),
    permille: cases.permille.map(permilleText),
}));
"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "helpers.js"
        path.write_text(script, encoding="utf-8")
        done = subprocess.run([node, str(path)], input=json.dumps(cases), capture_output=True, text=True,
                              timeout=60, check=True)
    return json.loads(done.stdout)


class CompactRows(unittest.TestCase):
    def test_number_keys_and_training_cells_go(self):
        p = payload([compact_row("amy", coins=1234, hp=-5, rate=8808108, training="Attack 10 [+2] (0.5%)", train=[0]),
                     compact_row("bob", hp=0, training="Mining 20 (0.9%), Attack 10 [+2] (0.5%)", train=[1, 0]),
                     compact_row("cat", training="", train=[])])
        before = copy.deepcopy(p)
        slim = ws_snapshot(p, 4)
        self.assertEqual(p, before, "the bot's payload isn't changed")
        self.assertEqual(sorted(slim["slim"]["num"]), ["coins", "exprate", "hp"])
        amy = slim["rows"][0]
        for k in ("coins", "exprate", "hp", "graph"):
            self.assertNotIn(k, amy["keys"])
        self.assertIn("island", amy["keys"], "not a number")
        self.assertNotIn("training", amy["cells"])
        self.assertEqual(amy["train"], [0])
        self.assertNotIn("training", slim["rows"][2]["cells"], "an empty one too")
        self.assertEqual(restore4(slim), shown(p))

        three = ws_snapshot(p, 3)
        self.assertNotIn("num", three["slim"])
        self.assertEqual(three["rows"][0]["cells"]["training"], "Attack 10 [+2] (0.5%)")
        self.assertNotIn("train", three["rows"][0], "protocol 3 pages don't read it")
        self.assertEqual(three["rows"][0]["keys"]["coins"], [-1234])
        self.assertLess(len(json.dumps(slim)), len(json.dumps(three)))

    def test_what_the_page_cant_make_stays(self):
        a, b = compact_row("amy", coins=5, training="Attack 10 [+2] (0.6%)", train=[0]), compact_row("bob", coins=7)
        b["keys"]["coins"] = [-7.5, "bob"]
        c = compact_row("cat", training="Attack 10", train=[0])
        d = compact_row("dan", training="Attack 10 [+2] (0.5%)", train=[5])
        e = compact_row("eve", training="Attack 10 [+2] (0.5%)", train=[0])
        e["skills"][0] = [10, 12, "5"]
        p = payload([a, b, c, d, e])
        slim = ws_snapshot(p, 4)
        self.assertNotIn("coins", slim["slim"]["num"], "bob's key isn't his cell's")
        self.assertIn("exprate", slim["slim"]["num"])
        for r in slim["rows"]:
            self.assertIn("training", r["cells"], r["name"])
        self.assertEqual(restore4(slim), shown(p))
        self.assertEqual(ws_snapshot(payload([compact_row("İlker")]), 4)["slim"],
                         {"alias": {}, "ties": [], "names": [], "num": []})

    def test_cell_number(self):
        self.assertEqual([cell_number(t) for t in NUM_CELLS], [
            1264, 10, 0, 1, 1105, 24160295050, -15, -550, -1234, 9.5, 3, 0.1, 26114845, 0, 0,
            None, None, None, None, None, None, None, None])
        self.assertIsNone(cell_number(None))

    def test_the_bots_rows(self):
        from bot import playerlist
        from bot.ravenfall import Character
        from test_query_players import _v0983_row

        def stats(row, **levels):
            for skill, (level, bonus, part) in levels.items():
                needed = playerlist.ravenpy.experience_for_level(level + 1)
                row["stats"][skill].update(level=level, currentvalue=level, maxlevel=bonus, experience=needed * part)
            return row

        rows = [
            stats(_v0983_row(name="amy", id="1", training="Mining", taskargument="mining", coins=1234567),
                  mining=(476, 476, 0.07249)),
            stats(_v0983_row(name="bob", id="2", training="Fighting", taskargument="ranged", inraid=True,
                             combat={"dps": 1234.4, "hps": 0.0, "totaldamage": 5, "kills": 3}),
                  ranged=(169, 182, 0.99449), health=(821, 821, 0.896), slayer=(5, 5, 0.0)),
            stats(_v0983_row(name="cat", id="3", training="Fighting", taskargument="all"),
                  attack=(797, 1075, 0.442), health=(818, 818, 0.0005), strength=(999, 999, 0.9996)),
            _v0983_row(name="dan", id="4"),
        ]
        bot = playerlist.build_player_payload("town1", [Character(r) for r in rows],
                                              {"1": [[0, 2.5]], "2": [[0, 1000.0]]}, multiplier={}, village={},
                                              event_text="")
        slim = ws_snapshot(bot, 4)
        self.assertTrue({"exprate", "coins", "level", "dps", "kills", "damage", "hp"} <= set(slim["slim"]["num"]))
        for r in slim["rows"]:
            self.assertNotIn("training", r["cells"], r["name"])
        shown_rows = {r["name"]: r for r in restore4(slim)["rows"]}
        for r in bot["rows"]:
            self.assertEqual(shown_rows[r["name"]]["cells"]["training"], r["cells"]["training"])
            for k in slim["slim"]["num"]:
                self.assertEqual(shown_rows[r["name"]]["keys"][k], r["keys"][k], k)
        self.assertEqual(bot["rows"][1]["cells"]["training"], "Ranged 169 [+13] (99.4%), Health 821 (89.6%), Slayer 5 (0.0%)")

    def test_real_training_cells(self):
        for skills, train, text in REAL_TRAINING:
            self.assertEqual(training_cell(SKILL_NAMES, skills, train), text)
        self.assertIsNone(training_cell(SKILL_NAMES, REAL_TRAINING[0][0], [18]))
        self.assertIsNone(training_cell(SKILL_NAMES, REAL_TRAINING[0][0], [True]))
        self.assertIsNone(training_cell(None, REAL_TRAINING[0][0], [0]))

    def test_the_page_makes_the_same(self):
        permille = [0, 5, 9, 10, 472, 996, 1000, 1004, 12345, -5, -472]
        got = run_page_helpers({"training": [[SKILL_NAMES, s, t] for s, t, _ in REAL_TRAINING],
                                "numbers": NUM_CELLS, "permille": permille})
        if got is None:
            self.skipTest("no node")
        self.assertEqual(got["training"], [text for _, _, text in REAL_TRAINING])
        self.assertEqual(got["numbers"], [cell_number(t) for t in NUM_CELLS])
        self.assertEqual(got["permille"], [permille_text(p) for p in permille])

    def test_applying_deltas_gives_the_new_payload(self):
        rng = random.Random(9)
        names = ["amy", "bob", "cat", "dan", "eve"]

        def random_payload(at_s):
            rows = []
            for name in names:
                if rng.random() < 0.2:
                    continue
                level, part = rng.choice([(10, 5), (10, 6), (11, 0)])
                skills = [[level, level + 2, part], [20, 20, rng.choice([9, 10])]]
                train = rng.choice([[0], [1, 0], []])
                text = training_cell(["Attack", "Mining"], skills, train)
                if rng.random() < 0.1:
                    text = "Attack (odd)"
                r = compact_row(name, coins=rng.choice([0, 5, 1234]), hp=rng.choice([0, -3, 40]),
                                rate=rng.choice([0, 999, 1000]), training=text, skills=skills, train=train)
                start = at_s - 600
                r["series"] = {"exp": [[t, rng.choice([1, 2])] for t in range(start, at_s, 20)], "dps": [], "hps": []}
                rows.append(r)
            when = datetime.fromtimestamp(at_s, timezone.utc)
            return payload(rows, at=when.isoformat())

        at_s = 1_800_000_000
        old = random_payload(at_s)
        wire = unpacked(ws_snapshot(old, 4))
        whole = 0
        for _ in range(200):
            at_s += 15
            new = random_payload(at_s)
            d = payload_delta(old, new, 4)
            if d is None:  # A key or cell left out now and not before: the page gets it whole
                whole += 1
                wire = unpacked(ws_snapshot(new, 4))
            else:
                wire = apply_delta(wire, json.loads(json.dumps(d)), at_s - 630)
            self.assertEqual(restore4(wire), restore4(unpacked(ws_snapshot(new, 4))))
            old = new
        self.assertLess(whole, 100)


if __name__ == "__main__":
    unittest.main()
