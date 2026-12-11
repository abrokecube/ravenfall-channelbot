"""Graph deltas for the player page (`web/playerdelta.py`)."""

from __future__ import annotations

import random
import unittest

from web.playerdelta import apply_change, history_delta, payload_delta, series_change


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


AT = "2027-01-15T08:00:00.123456+00:00"  # 1800000000.123456


def payload(rows, v=2):
    return {"v": v, "at": AT, "count": len(rows), "rows": rows}


def row(name, exp=(), dps=(), hps=(), cells=None):
    return {"name": name, "cells": cells or {"name": name},
            "series": {"exp": [list(p) for p in exp], "dps": [list(p) for p in dps], "hps": [list(p) for p in hps]}}


class PayloadDelta(unittest.TestCase):
    def test_only_changed_graphs(self):
        # The window starts at T + 10: T has aged out.
        T = 1_800_000_000 - 640
        old = payload([row("amy", exp=[(T, 1), (T + 20, 2)]), row("dan", dps=[(T + 20, 5)])])
        new = payload([row("amy", exp=[(T + 20, 2), (T + 40, 3)]),
                       row("dan", dps=[(T + 20, 5)], cells={"name": "dan", "x": "1"}),
                       row("zed", hps=[(T + 40, 7)])])
        d = payload_delta(old, new)
        rows = {r["name"]: r for r in d["rows"]}
        self.assertEqual(rows["amy"]["series_delta"], {"exp": [T + 40, [[T + 40, 3]]]})
        self.assertEqual(rows["dan"]["series_delta"], {})
        self.assertEqual(rows["dan"]["cells"], {"name": "dan", "x": "1"}, "the text goes whole")
        self.assertEqual(rows["zed"]["series_delta"], {"hps": [None, [[T + 40, 7]]]})
        self.assertTrue(all("series" not in r for r in d["rows"]))
        self.assertEqual(d["count"], 3)

    def test_old_versions_go_whole(self):
        self.assertIsNone(payload_delta(payload([], v=1), payload([])))
        self.assertIsNone(payload_delta(payload([]), payload([], v=1)))
        self.assertIsNone(payload_delta(None, payload([])))
        self.assertIsNone(payload_delta(payload([]), {"v": 2, "status": "offline"}))


class HistoryDelta(unittest.TestCase):
    def test_every_player_listed_and_changes_only(self):
        T = 1_800_000_000 - 600
        old = {"v": 2, "range": 3600, "step": 24, "at": AT,
               "rows": {"amy": {"exp": [[T, 1]]}, "gone": {"exp": [[T, 1]]}}}
        new = {"v": 2, "range": 3600, "step": 24, "at": AT,
               "rows": {"amy": {"exp": [[T, 1], [T + 24, 2]]}, "new": {"dps": [[T + 24, 3]]}}}
        d = history_delta(old, new)
        self.assertEqual(d["rows"], {"amy": {"exp": [T + 24, [[T + 24, 2]]]}, "new": {"dps": [None, [[T + 24, 3]]]}})
        self.assertEqual((d["range"], d["step"]), (3600, 24))

    def test_another_range_or_version_goes_whole(self):
        a = {"v": 2, "range": 3600, "step": 24, "at": AT, "rows": {}}
        self.assertIsNone(history_delta(a, {**a, "range": 1800}))
        self.assertIsNone(history_delta(a, {**a, "step": 12}))
        self.assertIsNone(history_delta({**a, "v": 1}, a))


if __name__ == "__main__":
    unittest.main()
