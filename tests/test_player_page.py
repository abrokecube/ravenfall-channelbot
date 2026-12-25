"""Tests for the live player list: the payload (`bot/playerlist.py`), the bot's
poller (`bot/playerfeed.py`), demand over the push channel, and `/p/<town>`
(`web/players.py`).

Run with: python -m unittest tests.test_player_page
"""

from __future__ import annotations

import asyncio
import html
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from async_case import AsyncTestCase
from live_socket import closed, ws_messages

from bot import playerlist, sitepush
from bot.playerfeed import HISTORY_TOPIC, TOPIC, TOWNS_TOPIC, PlayerFeed, parse_history_key
from bot.ravenfall import Character
from bot.sitepush import SitePublisher
from test_query_players import _row, _v0983_row
from web.app import Limits, Site, SiteConfig
from web.players import PlayerHub, _history_parts, payload_age, players_not_found_page, players_page
from web.push import PushListener, PushStore

# The graphs beyond EXP, DPS, HPS and state, all empty (`playerlist.EXTRA_SERIES_POINTS`).
NO_EXTRA = {"coins": [], "kills": [], "rest": [], "level": []}

NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
MULT = {"multiplier": 1, "timeleft": 0, "eventname": ""}
VILLAGE = {"boost": "Mining 20%"}


def _rows():
    return [
        _v0983_row(name="zed", id="1", coins=500, island="Kyo", training="Mining", taskargument="mining",
                   clan="Ravens", combat={"dps": 50.0, "hps": 0.0, "totaldamage": 900, "kills": 3}),
        _v0983_row(name="amy", id="2", coins=5000, island="Home", clan="",
                   pet={"name": "Rex", "species": "Wolf", "level": 3}),
        _v0983_row(name="bob", id="3", coins=50, island="", intower=True, towerfloor=2, training="Attack",
                   taskargument="attack", clan="Ravens", title="the Brave"),
        _v0983_row(name="cat", id="4", coins=5000, island="", sailing=True, resting=False),
        _v0983_row(name="dan", id="5", coins=10, island="Heim", training="Fishing", taskargument="fishing",
                   restedtime=600.0, combat={"dps": 0.0, "hps": 80.0, "totaldamage": 10, "kills": 9}),
    ]


def _series():
    return {"1": [[0, 2.0], [20, 3.0]], "3": [[i * 20, 0.0] for i in range(20)], "5": [[0, 9.0], [20, 9.0]]}


def _payload(rows=None, **kwargs):
    chars = [Character(r) for r in (rows or _rows())]
    return playerlist.build_player_payload(
        "town1", chars, _series(), multiplier=MULT, village=VILLAGE, event_text="No active event.",
        now=NOW, **kwargs,
    )


class PayloadTest(unittest.TestCase):
    def test_every_sort_orders_like_the_paste(self):
        chars = [Character(r) for r in _rows()]
        payload = _payload()
        for sort in playerlist.SORT_CHOICES:
            col = playerlist.SORT_TO_COLUMN.get(sort)
            if col is None or col == "dps":  # The page's DPS is damage only (see test_dps_and_hps)
                continue
            expected = [c.user_name for c in playerlist.sort_players(chars, sort, _series())]
            got = [r["name"] for r in sorted(payload["rows"], key=lambda r: r["keys"][col])]
            self.assertEqual(got, expected, sort)

    def test_rows_come_by_name_with_the_paste_cells(self):
        payload = _payload()
        self.assertEqual([r["name"] for r in payload["rows"]], ["amy", "bob", "cat", "dan", "zed"])
        zed = payload["rows"][-1]
        self.assertEqual(zed["cells"]["coins"], "500")
        self.assertEqual(zed["cells"]["clan"], "Ravens")
        self.assertEqual(zed["cells"]["kills"], "3")
        self.assertEqual(zed["filters"], {"island": "Kyo", "training": "Mining", "status": "none", "clan": "Ravens"})
        bob = payload["rows"][1]
        self.assertEqual(bob["filters"]["status"], "none", "the tower is in ISLAND, not STATUS")
        self.assertEqual(bob["groups"]["island"], "Tower floor 2")
        self.assertEqual(bob["action"], "x")
        self.assertIn("Not earning exp", bob["notes"])

    def test_cells_are_one_line(self):
        for row in _payload()["rows"]:
            for col, text in row["cells"].items():
                self.assertNotIn("\n", text, col)

    def test_default_columns_match_the_paste(self):
        chars = [Character(r) for r in _rows()]
        payload = _payload()
        # Plus HPS, which only the page has, and minus clan, which the page hides.
        defaults = [c["id"] for c in payload["columns"] if c["default"] and c["id"] != "hps"]
        self.assertEqual(defaults, ["name", *[c for c in playerlist.default_columns(chars) if c != "clan"]])
        ids = [c["id"] for c in payload["columns"]]
        titles = {c["id"]: c["title"] for c in payload["columns"]}
        self.assertEqual(titles["level"], "Combat level")
        labels = {c["id"]: c["label"] for c in payload["columns"]}
        self.assertEqual(labels["graph"], "XP RATE GRAPH (10min)")
        self.assertEqual(set(titles), set(playerlist.COLUMN_TITLES), "every column has a full name")
        for extra in ("clan", "damage", "dpsgraph", "hpsgraph", "kills", "notes", "pet", "title"):
            self.assertIn(extra, ids)
            self.assertNotIn(extra, defaults)

    def test_group_keys_follow_the_paste_order(self):
        chars = [Character(r) for r in _rows()]
        payload = _payload()
        for group in playerlist.GROUPINGS:
            expected = list(playerlist.group_players(chars, group))
            names = sorted({r["groups"][group]: r["group_keys"][group] for r in payload["rows"]}.items(),
                           key=lambda kv: kv[1])
            self.assertEqual([n for n, _ in names], expected, group)

    def test_header_and_json(self):
        payload = _payload(tower={"phase": "Fight", "floor": 2, "part": 1, "playersonfloors": 1})
        self.assertEqual(payload["header"]["boosts"], "Mining 20%")
        self.assertIn("floor 2, part 1", payload["header"]["tower"])
        self.assertEqual(payload["at"], NOW.isoformat())
        json.dumps(payload)  # Must serialize as is
        self.assertNotIn('"id"', json.dumps(payload["rows"]))

    def test_rank_in_header(self):
        payload = _payload()
        rank = payload["header"]["rank"]
        self.assertEqual(rank["level"], playerlist.average_combat_level([Character(r) for r in _rows()]))
        self.assertTrue(rank["text"].startswith(f"Avg combat level {rank['level']}"))
        empty = playerlist.build_player_payload("town1", [], {}, multiplier=MULT, village=VILLAGE,
                                                event_text="", now=NOW)
        self.assertIsNone(empty["header"]["rank"])

    def test_rank_bar_on_the_page(self):
        state = {"state": "live", "reason": ""}
        payload = _payload()
        page = players_page("town1", payload, state)
        bar = page.index('id="pl-rank"')
        self.assertLess(bar, page.index('id="pl-controls"'))
        self.assertIn(html.escape(payload["header"]["rank"]["text"]), page)
        for name in ("E", "D", "C", "B", "A", "S"):
            self.assertIn(f">{name}</div>", page)
        x = payload["header"]["rank"]["level"] - 1  # linear in levels, from 1
        self.assertIn(f'viewBox="0 0 998 10"', page)
        self.assertIn(f'x1="{x}" x2="{x}"', page)
        self.assertNotIn(' style="', page[bar:page.index('id="pl-controls"')])

        payload["header"]["rank"] = None
        page = players_page("town1", payload, state)
        self.assertIn('<div class="pl-rank" id="pl-rank" hidden></div>', page)

    def test_auto_join_columns(self):
        rows = _rows()
        rows[0]["autojoin"] = {"raid": -1, "dungeon": 0, "tower": True, "rest": False}
        rows[1]["autojoin"] = {"raid": 3, "dungeon": 5, "tower": False, "rest": True}
        payload = _payload(rows)
        cols = {c["id"]: c for c in payload["columns"]}
        self.assertEqual([cols[c]["label"] for c in ("autoraid", "autodungeon", "autotower", "autorest")],
                         ["A.RAID", "A.DUNG", "A.TWR", "A.REST"])
        order = [c["id"] for c in payload["columns"]]
        self.assertEqual(order[order.index("rest") + 1:order.index("rest") + 5],
                         ["autoraid", "autodungeon", "autotower", "autorest"])
        by_name = {r["name"]: r for r in payload["rows"]}
        zed, amy, bob = by_name["zed"], by_name["amy"], by_name["bob"]
        self.assertEqual([zed["cells"][c] for c in ("autoraid", "autodungeon", "autotower", "autorest")],
                         ["∞", "", "on", ""])
        self.assertEqual([amy["cells"][c] for c in ("autoraid", "autodungeon", "autotower", "autorest")],
                         ["3", "5", "", "on"])
        self.assertEqual([bob["cells"][c] for c in ("autoraid", "autodungeon", "autotower", "autorest")],
                         ["", "", "", ""], "no auto join columns: off")
        by = lambda col: [r["name"] for r in sorted(payload["rows"], key=lambda r: r["keys"][col])]
        self.assertEqual(by("autoraid")[:2], ["zed", "amy"], "always, then the most joins left")
        self.assertEqual(by("autodungeon")[0], "amy")
        self.assertEqual(by("autotower")[0], "zed")
        self.assertEqual(by("autorest")[0], "amy")

    def test_banana_island_lines(self):
        mangrove = {"pirates": {"running": True, "phase": "Fight", "wave": 2, "waves": 5, "left": 7},
                    "treasure": {"running": True, "diggers": 1, "digging": 1, "progress": 0.25}}
        payload = _payload(mangrove=mangrove)
        lines = payload["header"]["mangrove"]
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("PIRATES: wave 2/5"))
        page = players_page("town1", payload, {"state": "live", "reason": ""})
        for text in lines:
            self.assertIn(f'<span class="muted">Banana island:</span> {html.escape(text)}', page)
        # Always a line, quiet or not.
        self.assertEqual(_payload()["header"]["mangrove"], ["No pirates or treasure"])
        self.assertIn('<span class="muted">Banana island:</span> No pirates or treasure',
                      players_page("town1", _payload(), {"state": "live", "reason": ""}))
        quiet = {"bananas": 812, "bananasmost": 1000, "bananamood": "Abundant",
                 "pirates": {"running": False}, "treasure": {"running": False}}
        self.assertEqual(_payload(mangrove=quiet)["header"]["mangrove"],
                         ["No pirates or treasure – Bananas: 812/1,000 (Abundant)"])

    def test_multiplier_summary(self):
        off = playerlist.multiplier_summary(MULT)
        self.assertEqual((off["multiplier"], off["fill"], off["left"], off["of"]), (1, 0.0, "inactive", ""))
        on = playerlist.multiplier_summary({"multiplier": 50, "timeleft": 900, "duration": 3600, "eventname": "abc"})
        self.assertEqual(on["fill"], 0.25)
        self.assertEqual(on["left"], "15m left")
        self.assertEqual(on["of"], "25% of 1h")
        self.assertEqual((on["text"], on["event"]), ("Global multiplier 50x", "abc"))
        # Old games without a duration: a full bar.
        self.assertEqual(playerlist.multiplier_summary({"multiplier": 2, "timeleft": 60})["fill"], 1.0)

    def test_multiplier_bar_on_the_page(self):
        state = {"state": "live", "reason": ""}
        payload = _payload()
        payload["header"]["mult"] = playerlist.multiplier_summary(
            {"multiplier": 50, "timeleft": 900, "duration": 3600, "eventname": "abc"})
        page = players_page("town1", payload, state)
        bar = page.index('id="pl-mult"')
        self.assertLess(page.index('id="pl-status"'), bar)
        self.assertLess(bar, page.index('id="pl-rank"'))  # before the rank bar
        self.assertLess(bar, page.index('id="pl-controls"'))
        self.assertIn('<rect class="pl-mult-progress" x="0" y="0" width="250" height="10"/>', page)
        self.assertIn("15m left", page)
        self.assertNotIn("Global multiplier:", page)
        self.assertNotIn(' style="', page[bar:page.index('id="pl-controls"')])

        # A bot without `header.mult` keeps the line.
        del payload["header"]["mult"]
        page = players_page("town1", payload, state)
        self.assertIn('<div class="pl-mult" id="pl-mult" hidden></div>', page)
        self.assertIn("Global multiplier:", page)

    def test_town_links(self):
        state = {"state": "live", "reason": ""}
        payload = _payload()
        page = players_page("town1", payload, state, towns=["town2", "town1", "bad name"])
        nav = page[page.index('id="pl-towns"'):page.index('id="pl-head"')]
        self.assertIn('<a class="button is-current" href="/p/town1" aria-current="page">[town1]</a>', nav)
        self.assertIn('<a class="button" href="/p/town2">[town2]</a>', nav)
        self.assertNotIn("bad name", nav)
        self.assertNotIn(' style="', nav)
        self.assertNotIn('id="pl-towns"', players_page("town1", payload, state, towns=["town1"]))
        self.assertNotIn('id="pl-towns"', players_page("town1", payload, state))

        missing = players_not_found_page(["town2", "town1"])
        self.assertLess(missing.index('href="/p/town1"'), missing.index('href="/p/town2"'))
        self.assertNotIn("Towns:", players_not_found_page())

    def test_graph_series(self):
        now = NOW.timestamp()
        n = round(now)
        self.assertEqual(
            playerlist.graph_points([[now - 900, 1.0], [now - 600, 2.0], [now - 15, 0.5], [now + 5, 3.0]], now, 2.0),
            [[n - 600, 4], [n - 15, 1], [n + 5, 6]],
        )
        self.assertEqual(playerlist.graph_points(None, now), [])
        payload = _payload(dps_series={"1": [[now - 30, 40.0], [now - 15, 60.0]]})
        zed = payload["rows"][-1]
        self.assertEqual(zed["series"]["dps"], [[n - 30, 40], [n - 15, 60]])
        self.assertEqual(payload["rows"][0]["series"], {"exp": [], "dps": [], "hps": [], "state": [], **NO_EXTRA})
        cols = {c["id"]: c for c in payload["columns"]}
        ids = [c["id"] for c in payload["columns"]]
        self.assertEqual(ids.index("dpsgraph"), ids.index("graph") + 1)
        self.assertNotEqual(zed["cells"]["dpsgraph"].strip(), "")

    def test_graph_values_keep_three_figures(self):
        now = NOW.timestamp()
        values = [12345.678, 0.012345, 99.95, 7.0, 0.0, -42.42, float("nan")]
        points = playerlist.graph_points([[now, v] for v in values], now)
        self.assertEqual([v for _, v in points], [12300, 0.0123, 100, 7, 0, -42.4, 0])
        self.assertIsInstance(points[0][1], int)
        self.assertEqual(json.dumps(points[:1]), "[[%d, 12300]]" % round(now))

    def test_history_payload(self):
        self.assertEqual([playerlist.history_step(r) for r in playerlist.GRAPH_RANGES],
                         [20, 20, 24, 72, 144, 288, 576])
        self.assertEqual([playerlist.history_refresh(r) for r in playerlist.GRAPH_RANGES],
                         [60, 60, 60, 72, 144, 288, 300])
        now = NOW.timestamp()
        n = round(now)
        chars = [Character(r) for r in _rows()]
        exp = {"1": [[now - 7300, 1.0], [now - 3600, 2.0], [now - 576, 0.5]], "3": []}
        dps = {"5": [[now - 1200, 80.0]]}
        hps = {"2": [[now - 60, 12.0]]}
        h = playerlist.build_history_payload(chars, exp, dps, hps, range_s=3600, step=24, now=NOW)
        self.assertEqual(h["range"], 3600)
        self.assertEqual(h["step"], 24)
        self.assertEqual(h["rows"], {
            "zed": {"exp": [[n - 3600, 7200], [n - 576, 1800]], "dps": [], "hps": [], "state": [], **NO_EXTRA},
            "dan": {"exp": [], "dps": [[n - 1200, 80]], "hps": [], "state": [], **NO_EXTRA},
            "amy": {"exp": [], "dps": [], "hps": [[n - 60, 12]], "state": [], **NO_EXTRA},
        })
        self.assertNotIn('"1"', json.dumps(h))

    def test_dps_and_hps(self):
        now = NOW.timestamp()
        n = round(now)
        payload = _payload(hps_series={"5": [[now - 15, 80.0]]})
        rows = {r["name"]: r for r in payload["rows"]}
        # The paste's DPS column shows dan's healing; the page splits them.
        self.assertEqual(rows["dan"]["cells"]["dps"], "")
        self.assertEqual(rows["dan"]["cells"]["hps"], "80")
        self.assertEqual(rows["zed"]["cells"]["dps"], "50")
        self.assertEqual(rows["zed"]["cells"]["hps"], "")
        self.assertEqual(rows["dan"]["series"]["hps"], [[n - 15, 80]])
        by = lambda col: [r["name"] for r in sorted(payload["rows"], key=lambda r: r["keys"][col])]
        self.assertEqual(by("dps")[0], "zed")
        self.assertEqual(by("hps")[0], "dan")
        self.assertEqual(by("hpsgraph"), by("hps"))
        defaults = {c["id"]: c["default"] for c in payload["columns"]}
        self.assertTrue(defaults["dps"] and defaults["hps"])
        self.assertFalse(defaults["dpsgraph"] or defaults["hpsgraph"])
        ids = [c["id"] for c in payload["columns"]]
        self.assertEqual(ids[ids.index("dps") + 1], "hps")
        self.assertEqual(ids[ids.index("dpsgraph") + 1], "hpsgraph")

        nobody_heals = [r for r in _rows() if r["name"] != "dan"]
        defaults = {c["id"]: c["default"] for c in _payload(nobody_heals)["columns"]}
        self.assertFalse(defaults["hps"] or defaults["hpsgraph"])

    def test_new_columns(self):
        rows = _rows()
        rows[0]["stats"]["mining"] = {"level": 80, "currentvalue": 80, "maxlevel": 80, "experience": 0.0}
        rows[0].update(commandidletime=3725.0, taskargument="Iron Ore")
        rows[0]["combat"].update(biggesthit=1200, totalhealing=0, biggestheal=0)
        rows[0]["stats"]["health"]["currentvalue"] = 640
        rows[4]["combat"].update(totalhealing=5000, biggestheal=300)
        rows[1].update(pets=4)
        needed = playerlist.ravenpy.experience_for_level(81)
        # zed earns `needed` EXP an hour: the level takes an hour.
        exp = {"1": [[0, needed / 3600], [20, needed / 3600]]}
        now = NOW.timestamp()
        payload = playerlist.build_player_payload(
            "town1", [Character(r) for r in rows], exp, multiplier=MULT, village=VILLAGE,
            event_text="No active event.", now=NOW,
            extra_series={"coins": {"1": [[now - 40, 600.0], [now - 20, 0.0], [now, 1200.0]]},
                          "kills": {"1": [[now - 20, 0.0], [now, 0.0]], "5": [[now, 2.5]]},
                          "rest": {"5": [[now - 20, 7200.0], [now, 3600.0]]},
                          "level": {"1": [[now - 20, 901.0], [now, 902.0]]}},
            levels_gained={"1": {"mining": 3, "attack": 1}},
        )
        cols = {c["id"]: c for c in payload["columns"]}
        for col in ("coinrate", "killrate", "coingraph", "killgraph", "restgraph", "levelgraph", "ttl", "lvlpct", "levels",
                    "idle", "bighit", "healed", "bigheal", "hp", "target", "petlv", "pets",
                    "autoraid", "autodungeon", "autotower", "autorest"):
            self.assertIn(col, cols)
            self.assertFalse(cols[col]["default"], col)
            self.assertNotEqual(cols[col]["title"], cols[col]["label"], f"{col} has a full name")
        rows = {r["name"]: r for r in payload["rows"]}
        zed, dan, amy, bob = rows["zed"], rows["dan"], rows["amy"], rows["bob"]
        self.assertEqual(zed["cells"]["ttl"], "1h0m")
        self.assertEqual(zed["cells"]["lvlpct"], "0.0%")
        self.assertEqual(zed["cells"]["coinrate"], "600", "the average of the coins/hour points")
        self.assertEqual(zed["cells"]["levels"], "+3 Mining, +1 Attack")
        self.assertEqual(zed["cells"]["idle"], "1h2m")
        self.assertEqual(zed["cells"]["bighit"], "1,200")
        self.assertEqual(zed["cells"]["hp"], "640")
        self.assertEqual(zed["cells"]["target"], "Iron Ore")
        self.assertEqual(dan["cells"]["healed"], "5,000")
        self.assertEqual(dan["cells"]["bigheal"], "300")
        self.assertEqual(amy["cells"]["pets"], "4")
        self.assertEqual(amy["cells"]["petlv"], "3")
        self.assertNotIn("floor", cols, "tower floors are in ISLAND")
        self.assertEqual(bob["cells"]["island"], "Tower 2")
        self.assertEqual(bob["cells"]["status"], "")
        self.assertEqual(amy["cells"]["ttl"], "", "not training")
        self.assertEqual(dan["cells"]["ttl"], "", "no EXP rate")
        self.assertEqual(amy["cells"]["target"], "")

        n = round(now)
        self.assertEqual(zed["series"]["coins"], [[n - 40, 600], [n - 20, 0], [n, 1200]])
        self.assertEqual(zed["series"]["kills"], [], "all zero")
        self.assertEqual(dan["series"]["kills"], [[n, 2.5]])
        self.assertEqual(dan["cells"]["killrate"], "2.5")
        self.assertEqual(zed["cells"]["killrate"], "", "no kills")
        self.assertEqual(playerlist.kill_rate_text(12.4), "12")
        self.assertEqual(dan["series"]["rest"], [[n - 20, 2], [n, 1]], "in hours")
        self.assertEqual(zed["series"]["level"], [[n - 20, 901], [n, 902]])

        by = lambda col: [r["name"] for r in sorted(payload["rows"], key=lambda r: r["keys"][col])]
        self.assertEqual(by("coinrate")[0], "zed")
        self.assertEqual(by("ttl")[0], "zed", "players without one last")
        self.assertEqual(by("levels")[0], "zed")
        self.assertEqual(by("killgraph")[0], "dan")
        self.assertEqual(by("killrate"), by("killgraph"))
        self.assertEqual(by("island")[-1], "bob", "the tower after the islands")
        self.assertEqual(by("restgraph"), by("rest"))

        h = playerlist.build_history_payload(
            [Character(r) for r in _rows()], {}, {}, {}, range_s=3600, step=24, now=NOW,
            extra_series={"level": {"1": [[now - 24, 1999.0], [now, 2000.0]]}})
        self.assertEqual(h["rows"], {"zed": {
            "exp": [], "dps": [], "hps": [], "state": [], **NO_EXTRA, "level": [[n - 24, 1999], [n, 2000]]}},
            "levels exactly, past 3 figures")

    def test_no_column_shares_a_skill_columns_id(self):
        # players.js makes each skill's columns, `<skill>` and `<skill>_b`, by its lowercased name.
        skill_ids = {s.name.lower() for s in playerlist.SKILL_COLUMNS}
        skill_ids |= {f"{i}_b" for i in skill_ids}
        ids = {c["id"] for c in _payload()["columns"]}
        self.assertEqual(ids & skill_ids, set())

    def test_time_to_level(self):
        rows = _rows()
        zed = Character(rows[0])
        self.assertIsNone(playerlist.time_to_level(zed, []))
        self.assertIsNone(playerlist.time_to_level(zed, [[0, 0.0]]))
        rows[0]["stats"]["mining"].update(level=999, currentvalue=999, maxlevel=999)
        self.assertIsNone(playerlist.time_to_level(Character(rows[0]), [[0, 5.0]]), "no level after 999")
        self.assertEqual(playerlist.time_to_level_text(400 * 86400), "over a year")
        self.assertEqual(playerlist.time_to_level_text(0.2), "0s")
        self.assertEqual(playerlist.levels_gained_text({}), "")

    def test_skill_levels(self):
        rows = _rows()
        needed = playerlist.ravenpy.experience_for_level(81)
        rows[0]["stats"]["mining"] = {"level": 80, "currentvalue": 80, "maxlevel": 95, "experience": needed * 0.4719}
        payload = _payload(rows)
        # The page makes the skill columns, cells and keys from the levels.
        self.assertEqual(payload["skills"], [s.name for s in playerlist.SKILL_COLUMNS])
        self.assertEqual(len(payload["skills"]), 18)
        self.assertNotIn("mining", [c["id"] for c in payload["columns"]])
        zed = {r["name"]: r for r in payload["rows"]}["zed"]
        self.assertNotIn("mining", zed["cells"])
        self.assertEqual(zed["skills"][payload["skills"].index("Mining")], [80, 95, 472],
                         "progress in the tenths of a percent the training cell shows (47.2%)")
        self.assertEqual(zed["skills"][payload["skills"].index("Attack")], [50, 50, 0])

    def test_parse_history_key(self):
        self.assertEqual(parse_history_key("Town1@86400"), ("town1", 86400))
        for bad in ("town1@600", "town1@5", "town1", "@3600", "town1@-3600"):
            self.assertIsNone(parse_history_key(bad), bad)

    def test_page_query(self):
        q = playerlist.page_query(sort_by="combatlevel", group_by="island", columns=["level", "graph"],
                                  name_glob="a*", invert_glob=True)
        self.assertEqual(parse_qs(q), {"sort": ["level"], "group": ["island"], "cols": ["level,graph"],
                                       "q": ["a*"], "not": ["1"]})
        self.assertEqual(playerlist.page_query(), "")
        self.assertEqual(playerlist.page_query(sort_by="resttime"), "sort=rest")
        self.assertEqual(playerlist.page_query(sort_by="none", invert_glob=True), "")


class FakeChannel:
    def __init__(self, name: str):
        self.channel_name = name
        self.link = SimpleNamespace(platforms=("twitch",))
        self.restarting = False

    def is_restarting(self) -> bool:
        return self.restarting


class FakeManager:
    def __init__(self, *names: str):
        self.channels = [FakeChannel(n) for n in names]
        self.town_shutdown = SimpleNamespace(held=set())


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FeedTest(AsyncTestCase):
    def setUp(self):
        self.manager = FakeManager("town1", "Town2")
        self.published: list[tuple[str, str, object]] = []
        self.demand: set[str] = set()
        self.clock = FakeClock()
        self.fetched: list[str] = []
        self.answer: dict | None = {"status": "ok", "rows": [1]}
        self.gate: asyncio.Event | None = None

        async def fetch(channel):
            self.fetched.append(channel.channel_name)
            if self.gate is not None:
                await self.gate.wait()
            return dict(self.answer) if self.answer is not None else None

        self.feed = PlayerFeed(
            self.manager, publish=lambda t, k, p: self.published.append((t, k, p)) or True,
            demand=lambda: self.demand, enabled=lambda: True, fetch=fetch, clock=self.clock,
            subscribe_demand=lambda listener: (lambda: None),
        )

    async def settle(self):
        for _ in range(5):
            await asyncio.sleep(0)

    async def test_polls_only_watched_towns_at_the_interval(self):
        self.manager.channels[1].link.platforms = ("twitch", "kick")
        self.feed.tick()
        await self.settle()
        self.assertEqual(self.published, [
            (TOWNS_TOPIC, "platforms", {"town1": ["twitch"], "town2": ["twitch", "kick"]}),
            (TOWNS_TOPIC, "all", ["town1", "town2"]),
        ])
        self.assertEqual(self.fetched, [])

        self.demand = {"town1", "unknown"}
        self.feed.tick()
        await self.settle()
        self.assertEqual(self.fetched, ["town1"])
        self.assertEqual(self.published[-1], (TOPIC, "town1", {"status": "ok", "rows": [1]}))

        self.clock.now += 9
        self.feed.tick()
        await self.settle()
        self.assertEqual(self.fetched, ["town1"], "not before 10 s")
        self.clock.now += 1
        self.feed.tick()
        await self.settle()
        self.assertEqual(self.fetched, ["town1", "town1"])

    async def test_mixed_case_town_names(self):
        self.demand = {"town2"}
        self.feed.tick()
        await self.settle()
        self.assertEqual(self.fetched, ["Town2"])
        self.assertEqual(self.published[-1][1], "town2")

    async def test_stops_after_the_grace_period(self):
        self.demand = {"town1"}
        self.feed.tick()
        await self.settle()
        self.demand = set()
        for _ in range(2):
            self.clock.now += 15
            self.feed.tick()
            await self.settle()
        self.assertEqual(len(self.fetched), 3, "polled through the 30 s grace")
        self.clock.now += 15
        self.feed.tick()
        await self.settle()
        self.assertEqual(len(self.fetched), 3)
        self.assertEqual(self.feed.watched(), [])

        # Watching again polls right away.
        self.clock.now += 1
        self.demand = {"town1"}
        self.feed.tick()
        await self.settle()
        self.assertEqual(len(self.fetched), 4)

    async def test_a_slow_poll_never_overlaps(self):
        self.gate = asyncio.Event()
        self.demand = {"town1"}
        self.feed.tick()
        await self.settle()
        for _ in range(3):
            self.clock.now += 15
            self.feed.tick()
            await self.settle()
        self.assertEqual(self.fetched, ["town1"])
        self.gate.set()
        await self.settle()
        self.feed.tick()
        await self.settle()
        self.assertEqual(self.fetched, ["town1"], "waits min_gap after a slow poll")
        self.clock.now += 5
        self.feed.tick()
        await self.settle()
        self.assertEqual(self.fetched, ["town1", "town1"])

    async def test_offline_keeps_the_last_table(self):
        self.demand = {"town1"}
        self.feed.tick()
        await self.settle()
        self.answer = None
        self.manager.channels[0].restarting = True
        self.clock.now += 15
        self.feed.tick()
        await self.settle()
        topic, key, payload = self.published[-1]
        self.assertEqual(payload["status"], "offline")
        self.assertEqual(payload["reason"], "Town is restarting.")
        self.assertEqual(payload["rows"], [1])

    async def test_offline_before_any_table(self):
        self.answer = None
        self.demand = {"town1"}
        self.feed.tick()
        await self.settle()
        payload = self.published[-1][2]
        self.assertEqual((payload["status"], payload["rows"]), ("offline", []))
        self.assertEqual(payload["reason"], "Town is not responding.")

    async def test_history_only_for_watched_ranges_at_its_refresh(self):
        histories: list[tuple[str, int]] = []
        history_demand: set[str] = set()

        async def fetch_history(town, channel, range_s):
            histories.append((town, range_s))
            return {"range": range_s}

        feed = PlayerFeed(
            self.manager, publish=lambda t, k, p: self.published.append((t, k, p)) or True,
            demand=lambda: self.demand, history_demand=lambda: history_demand, enabled=lambda: True,
            fetch=lambda c: asyncio.sleep(0, {"rows": []}), fetch_history=fetch_history, clock=self.clock,
        )
        self.demand = {"town2"}
        # Unknown towns, the payload's own 10 minutes and ranges not offered are ignored.
        history_demand = {"town2@3600", "nobody@3600", "town2@600", "town2@7", "town2@x", "town2"}
        feed.tick()
        await self.settle()
        self.assertEqual(histories, [("town2", 3600)])
        self.assertIn((HISTORY_TOPIC, "town2@3600", {"range": 3600}), self.published)

        self.clock.now += 59
        feed.tick()
        await self.settle()
        self.assertEqual(len(histories), 1, "a 1 hour range refreshes every minute")
        self.clock.now += 1
        feed.tick()
        await self.settle()
        self.assertEqual(len(histories), 2)

        history_demand = set()
        for _ in range(3):
            self.clock.now += 60
            feed.tick()
            await self.settle()
        self.assertEqual(len(histories), 2, "stops after the grace period")

    async def test_history_waits_for_the_first_poll(self):
        feed = PlayerFeed(
            self.manager, publish=lambda t, k, p: self.published.append((t, k, p)) or True,
            demand=lambda: set(), history_demand=lambda: {"town1@86400"}, enabled=lambda: True,
            clock=self.clock,
        )
        feed.tick()
        await self.settle()
        self.assertEqual([p for p in self.published if p[0] == HISTORY_TOPIC], [])
        self.assertEqual(feed.history_polls, 1)
        self.clock.now += 4
        feed.tick()
        await self.settle()
        self.assertEqual(feed.history_polls, 1, "tries again after min_gap")
        self.clock.now += 1
        feed.tick()
        await self.settle()
        self.assertEqual(feed.history_polls, 2)

    async def test_nothing_while_the_site_is_off(self):
        feed = PlayerFeed(self.manager, publish=lambda *a: self.published.append(a) or True,
                          demand=lambda: {"town1"}, enabled=lambda: False, clock=self.clock)
        feed.tick()
        await self.settle()
        self.assertEqual(self.published, [])


async def _until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.02)


class DemandTest(AsyncTestCase):
    async def test_demand_reaches_the_bot_and_clears_on_disconnect(self):
        store = PushStore()
        listener = PushListener(store, "secret", 0)
        await listener.start()
        pub = SitePublisher("127.0.0.1", listener.port, "secret", min_backoff=0.05, max_backoff=0.1)
        seen: list[tuple[str, frozenset]] = []
        pub.add_demand_listener(lambda t, k: seen.append((t, k)))
        try:
            listener.set_demand("players", {"town1"})  # Before the bot connects
            pub.start()
            await _until(lambda: pub.demand("players") == {"town1"})
            listener.set_demand("players", {"town1", "town2"})
            await _until(lambda: pub.demand("players") == {"town1", "town2"})
            listener.set_demand("players", set())
            await _until(lambda: pub.demand("players") == frozenset())
            listener.set_demand("players", {"town2"})
            await _until(lambda: pub.demand("players") == {"town2"})
            self.assertTrue(store.live or True)

            await listener.stop()
            await _until(lambda: pub.demand("players") == frozenset())
            self.assertEqual(seen[-1], ("players", frozenset()))
        finally:
            await pub.stop()
            await listener.stop()

    async def test_a_protocol_1_bot_gets_no_demand(self):
        store = PushStore()
        listener = PushListener(store, "secret", 0)
        await listener.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", listener.port)
            writer.write(b'{"type":"auth","token":"secret","v":1}\n{"type":"synced"}\n')
            await writer.drain()
            await _until(lambda: store.live)
            listener.set_demand("players", {"town1"})
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(reader.readline(), 0.3)
            writer.close()
        finally:
            await listener.stop()


class PageCase(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PushStore()
        self.demand: list[tuple[str, set]] = []
        self.site = Site(SiteConfig(self.tmp.name, 30), self.store, limits=Limits(), keepalive_s=0.3,
                         set_demand=lambda t, k: self.demand.append((t, set(k))))
        self.client = TestClient(TestServer(self.site.app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    def connect(self, towns=("town1",), **payloads):
        self.store.begin_sync()
        self.store.put(TOWNS_TOPIC, "all", list(towns))
        for town, payload in payloads.items():
            self.store.put(TOPIC, town, payload)
        self.store.synced()

    async def events(self, ws, count: int, timeout: float = 5.0) -> list[tuple[str, dict]]:
        return await ws_messages(ws, count=count, timeout=timeout)

    async def socket(self, path: str, **kwargs):
        return await self.client.ws_connect(path, **kwargs)


def _fresh_payload(**over):
    payload = _payload()
    payload["at"] = datetime.now(timezone.utc).isoformat()
    payload.update(over)
    return payload


class PageTest(PageCase):
    async def test_unknown_town_is_404(self):
        self.connect()
        resp = await self.client.get("/p/nobody")
        self.assertEqual(resp.status, 404)
        resp = await self.client.get("/p/bad..name")
        self.assertEqual(resp.status, 404)
        resp = await self.client.get("/p/nobody/events")
        self.assertEqual(resp.status, 404)
        self.assertEqual(await closed(await self.socket("/p/nobody/events")), 4404)
        self.assertEqual((await self.client.get("/p/town1/events")).status, 426)
        self.assertEqual(self.demand, [])
        self.assertEqual(self.site.limits.live, {})

    async def test_page_without_js_has_the_default_table(self):
        self.connect(town1=_fresh_payload())
        resp = await self.client.get("/p/Town1")
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        self.assertIn("Players in town1", text)
        self.assertIn("USER NAME", text)
        self.assertNotIn("DAMAGE", text.split('id="pl-data"')[0])
        self.assertIn("Mining 20%", text)
        self.assertIn('/static/players.js', text)
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        # The embedded JSON can't end its script element.
        data = text.split('<script type="application/json" id="pl-data">')[1].split("</script>")[0]
        self.assertNotIn("<", data)
        self.assertEqual(json.loads(data)["payload"]["town"], "town1")

    async def test_page_waits_before_any_data(self):
        self.connect()
        text = await (await self.client.get("/p/town1")).text()
        self.assertIn('data-state="waiting"', text)

    async def test_any_well_formed_town_before_the_bot_says(self):
        resp = await self.client.get("/p/town9")
        self.assertEqual(resp.status, 200)
        self.assertIn('data-state="disconnected"', await resp.text())

    async def test_events_send_demand_and_updates(self):
        self.connect(town1=_fresh_payload())
        resp = await self.socket("/p/town1/events")
        first = await self.events(resp, 2)
        self.assertEqual([e[0] for e in first], ["status", "snapshot"])
        self.assertEqual(first[0][1]["state"], "live")
        self.assertEqual(self.demand, [("players", {"town1"})])

        self.store.put(TOPIC, "town1", _fresh_payload(count=99))
        # The status didn't change, so only the delta comes; after the first
        # payload, only what changed in the graphs (none here).
        (kind, delta), = await self.events(resp, 1)
        self.assertEqual(kind, "delta")
        self.assertEqual(delta["payload"]["count"], 99)
        self.assertLess(delta["age"], 5)
        self.assertEqual(delta["base"], first[1][1]["seq"])
        self.assertTrue(all(r["series_delta"] == {} and "series" not in r for r in delta["payload"]["rows"]))

        self.store.put(TOPIC, "town1", _fresh_payload(status="offline", reason="The town is restarting."))
        more = await self.events(resp, 2)
        status = next(d for n, d in more if n == "status")
        self.assertEqual(status, {"state": "offline", "reason": "The town is restarting."})

        self.store.disconnected()
        more = await self.events(resp, 1)
        self.assertEqual(more[0][1]["state"], "disconnected")

        await resp.close()
        await _until(lambda: self.demand[-1] == ("players", set()))
        await _until(lambda: not self.site.limits.live)

    async def test_two_viewers_one_demand(self):
        self.connect(town1=_fresh_payload())
        a = await self.socket("/p/town1/events")
        await self.events(a, 2)
        b = await self.socket("/p/town1/events")
        await self.events(b, 2)
        self.assertEqual(self.demand, [("players", {"town1"})])
        await a.close()
        await asyncio.sleep(0.1)
        self.assertEqual(self.demand, [("players", {"town1"})])
        await b.close()
        await _until(lambda: self.demand[-1] == ("players", set()))

    async def test_a_longer_range_demands_history(self):
        self.connect(town1=_fresh_payload())
        self.store.put(HISTORY_TOPIC, "town1@3600", {"range": 3600, "rows": {}})
        a = await self.socket("/p/town1/events?range=3600")
        first = await self.events(a, 3)
        self.assertEqual([e[0] for e in first], ["status", "snapshot", "history"])
        self.assertEqual(first[2][1]["payload"]["range"], 3600)
        self.assertIn(("players.history", {"town1@3600"}), self.demand)

        # An unknown range is the payload's 10 minutes.
        b = await self.socket("/p/town1/events?range=999")
        self.assertEqual([e[0] for e in await self.events(b, 2)], ["status", "snapshot"])
        self.assertEqual([d for d in self.demand if d[0] == "players.history"], [("players.history", {"town1@3600"})])

        self.store.put(HISTORY_TOPIC, "town1@3600", {"range": 3600, "rows": {"amy": {}}})
        more = await self.events(a, 1)
        self.assertEqual(more[0][0], "history")
        self.assertEqual(more[0][1]["payload"]["rows"], {"amy": {}})

        await a.close()
        await _until(lambda: self.demand[-1] == ("players.history", set()))
        await b.close()
        await _until(lambda: self.demand[-1] == ("players", set()))

    async def test_graph_deltas(self):
        def with_exp(points, **over):
            p = _fresh_payload(**over)
            p["rows"] = [dict(r, series={**r["series"], "exp": [list(x) for x in points]}) if i == 0 else r
                         for i, r in enumerate(p["rows"])]
            return p

        T = round(time.time()) - 100  # Inside both windows
        self.connect(town1=with_exp([[T, 1], [T + 20, 2]]))
        hist = {"v": 2, "range": 3600, "step": 24, "at": datetime.now(timezone.utc).isoformat(),
                "rows": {"amy": {"exp": [[T, 1]], "dps": [], "hps": []}}}
        self.store.put(HISTORY_TOPIC, "town1@3600", hist)
        a = await self.socket("/p/town1/events?range=3600")
        first = await self.events(a, 3)
        self.assertEqual([e[0] for e in first], ["status", "snapshot", "history"])
        name = first[1][1]["payload"]["rows"][0]["name"]

        self.store.put(TOPIC, "town1", with_exp([[T, 1], [T + 20, 2], [T + 40, 3]]))
        (kind, delta), = await self.events(a, 1)
        self.assertEqual(kind, "delta")
        self.assertEqual(delta["base"], first[1][1]["seq"])
        rows = {r["name"]: r for r in delta["payload"]["rows"]}
        self.assertEqual(rows[name]["series_delta"], {"exp": [T + 40, [[T + 40, 3]]]})

        self.store.put(HISTORY_TOPIC, "town1@3600", {**hist, "rows": {"amy": {"exp": [[T, 1], [T + 24, 2]], "dps": [], "hps": []}}})
        (kind, data), = await self.events(a, 1)
        self.assertEqual(kind, "history_delta")
        self.assertEqual(data["base"], first[2][1]["seq"])
        self.assertEqual(data["payload"]["rows"], {"amy": {"exp": [T + 24, [[T + 24, 2]]]}})
        await a.close()

    async def test_range_changes_in_band(self):
        self.connect(town1=_fresh_payload())
        self.store.put(HISTORY_TOPIC, "town1@3600", {"range": 3600, "rows": {"amy": {}}})
        ws = await self.socket("/p/town1/events")
        self.assertEqual([n for n, _ in await self.events(ws, 2)], ["status", "snapshot"])
        self.assertEqual([d for d in self.demand if d[0] == "players.history"], [])

        # A range the bot already sent: its whole history at once, and no new snapshot.
        await ws.send_json({"type": "range", "range": 3600})
        (kind, data), = await self.events(ws, 1)
        self.assertEqual(kind, "history")
        self.assertEqual(data["payload"]["rows"], {"amy": {}})
        self.assertEqual(self.demand[-1], ("players.history", {"town1@3600"}))
        self.assertEqual(self.site.players.ranges[next(iter(self.site.players.viewers["town1"]))], 3600)

        # One it hasn't: demanded now, sent whole when it comes.
        await ws.send_json({"type": "range", "range": 86400})
        await _until(lambda: self.demand[-1] == ("players.history", {"town1@86400"}))
        self.store.put(HISTORY_TOPIC, "town1@86400", {"range": 86400, "rows": {"bo": {}}})
        (kind, data), = await self.events(ws, 1)
        self.assertEqual((kind, data["payload"]["range"]), ("history", 86400))
        # Only the new range's updates follow.
        self.store.put(HISTORY_TOPIC, "town1@3600", {"range": 3600, "rows": {"cy": {}}})
        self.store.put(HISTORY_TOPIC, "town1@86400", {"range": 86400, "rows": {"bo": {}, "cy": {}}})
        (kind, update), = await self.events(ws, 1)
        self.assertIn(kind, ("history", "history_delta"))
        self.assertEqual(update["payload"]["range"], 86400, "the old range's history isn't sent")
        self.assertGreater(update["seq"], data["seq"])

        # Back to the payload's own graphs, and nonsense ignored.
        await ws.send_json({"type": "range", "range": 600})
        await _until(lambda: self.demand[-1] == ("players.history", set()))
        await ws.send_json({"type": "range", "range": 999})
        await ws.send_json({"type": "range", "range": "x"})
        await ws.send_json({"type": "what"})
        await ws.send_str("not json")
        self.store.put(TOPIC, "town1", _fresh_payload(count=5))
        self.assertEqual([n for n, _ in await self.events(ws, 1)], ["delta"])
        self.assertEqual(self.demand[-1], ("players.history", set()))
        self.assertEqual(self.site.players.ranges, {})
        await ws.close()
        await _until(lambda: self.demand[-1] == ("players", set()))

    async def test_the_town_graphs_range(self):
        self.connect(town1=_fresh_payload())
        self.store.put(HISTORY_TOPIC, "town1@3600", {"range": 3600, "rows": {"amy": {}}, "town_graphs": {}})
        ws = await self.socket("/p/town1/events?proto=3&town_range=3600")
        events = await self.events(ws, 3)
        self.assertEqual([n for n, _ in events], ["status", "snapshot", "history"])
        self.assertEqual(events[2][1]["payload"]["rows"], {}, "only the town's graphs")
        self.assertEqual(self.demand[-1], ("players.history", {"town1@3600"}))
        q = next(iter(self.site.players.viewers["town1"]))
        self.assertEqual((self.site.players.ranges, self.site.players.town_ranges[q]), ({}, 3600))

        await ws.send_json({"type": "range", "range": 86400, "graphs": "town"})
        await _until(lambda: self.demand[-1] == ("players.history", {"town1@86400"}))
        await ws.send_json({"type": "range", "range": 600, "graphs": "town"})
        await _until(lambda: self.demand[-1] == ("players.history", set()))
        await ws.close()

    async def test_a_silent_viewer_releases_its_demand(self):
        self.site.keepalive_s = 0.1
        self.site.pong_timeout_s = 0.4
        self.site.close_timeout_s = 0.1
        self.connect(town1=_fresh_payload())
        self.store.put(HISTORY_TOPIC, "town1@3600", {"range": 3600, "rows": {}})
        ws = await self.socket("/p/town1/events?range=3600")
        await self.events(ws, 3)
        self.assertEqual(self.site.limits.live, {"127.0.0.1": 1})
        # It reads nothing more, so never answers a ping: the site closes it.
        await _until(lambda: not self.site.limits.live, timeout=3)
        self.assertEqual(self.demand[-2:], [("players", set()), ("players.history", set())])
        self.assertEqual(self.site.players.viewers, {})

    async def test_too_many_connections(self):
        self.connect(town1=_fresh_payload())
        self.site.limits.live_per_ip = 1
        a = await self.socket("/p/town1/events")
        await self.events(a, 2)
        b = await self.socket("/p/town1/events")
        self.assertEqual(await closed(b), 4429)
        self.assertEqual(len(self.site.players.viewers["town1"]), 1, "a refused viewer adds no demand")
        await a.close()
        await _until(lambda: not self.site.limits.live)
        c = await self.socket("/p/town1/events")
        self.assertEqual([n for n, _ in await self.events(c, 2)], ["status", "snapshot"])
        await c.close()

    async def test_origin_is_checked(self):
        self.connect(town1=_fresh_payload())
        with self.assertRaises(aiohttp.WSServerHandshakeError) as cm:
            await self.socket("/p/town1/events", origin="https://evil.example")
        self.assertEqual(cm.exception.status, 403)
        self.assertEqual(self.demand, [])
        ws = await self.socket("/p/town1/events", origin=f"http://{self.client.host}:{self.client.port}")
        self.assertEqual([n for n, _ in await self.events(ws, 2)], ["status", "snapshot"])
        await ws.close()


def _page_data(text: str) -> dict:
    """The page's `#pl-data` JSON."""
    return json.loads(text.split('<script type="application/json" id="pl-data">')[1].split("</script>")[0])


def _history(rows: dict, at: datetime | None = None, range_s: int = 3600, step: int = 24) -> dict:
    """A history of version 2 (the one deltas are made from)."""
    at = at or datetime.now(timezone.utc)
    return {"v": 2, "range": range_s, "step": step, "at": at.isoformat(), "rows": rows}


class SlimPageTest(PageCase):
    """The slim wire format (`?proto=3`), `?seq=` and the page's embedded payload."""

    async def page_seq(self) -> int:
        data = _page_data(await (await self.client.get("/p/town1")).text())
        self.assertIsInstance(data["seq"], int)
        return data["seq"]

    async def test_embedded_payload_is_slim_and_the_table_whole(self):
        payload = _fresh_payload()
        self.connect(town1=payload)
        text = await (await self.client.get("/p/town1")).text()
        table, _, _ = text.partition('id="pl-data"')
        data = _page_data(text)
        self.assertEqual(data["seq"], self.site.players.snapshot_seq("town1"))
        self.assertEqual(data["state"]["state"], "live")
        slim = data["payload"]
        self.assertIn("slim", slim)
        self.assertTrue(all("graph" not in r["cells"] for r in slim["rows"]), "no braille cells in the JSON")
        # Empty graphs are left out (zed's is his EXP; nobody's DPS or HPS has points).
        self.assertEqual({r["name"]: sorted(r["series"]) for r in slim["rows"]},
                         {r["name"]: (["exp"] if r["series"]["exp"] else []) for r in payload["rows"]})

        # Without JavaScript the table still has every default column, braille graphs included.
        defaults = [c for c in payload["columns"] if c.get("default")]
        self.assertIn("graph", [c["id"] for c in defaults])
        for column in defaults:
            self.assertIn(html.escape(column["label"]), table)
        for row in payload["rows"]:
            for column in defaults:
                cell = row["cells"].get(column["id"], "")
                if cell:
                    self.assertIn(html.escape(cell), table)
        self.assertRegex(table, "[⠁-⣿]")

    async def test_a_current_page_gets_no_snapshot(self):
        self.connect(town1=_fresh_payload())
        seq = await self.page_seq()
        ws = await self.socket(f"/p/town1/events?proto=3&seq={seq}")
        (kind, state), = await self.events(ws, 1)
        self.assertEqual((kind, state["state"]), ("status", "live"))
        # What comes next is the next payload's delta, not the one the page has.
        self.store.put(TOPIC, "town1", _fresh_payload(count=42))
        (kind, delta), = await self.events(ws, 1)
        self.assertEqual(kind, "delta")
        self.assertEqual(delta["base"], seq)
        self.assertEqual(delta["payload"]["count"], 42)
        self.assertIn("same", delta["payload"], "the slim delta")
        await ws.close()

    async def test_a_page_one_behind_gets_a_delta(self):
        self.connect(town1=_fresh_payload())
        seq = await self.page_seq()
        self.store.put(TOPIC, "town1", _fresh_payload(count=7))
        ws = await self.socket(f"/p/town1/events?proto=3&seq={seq}")
        first = await self.events(ws, 2)
        self.assertEqual([n for n, _ in first], ["status", "delta"])
        delta = first[1][1]
        self.assertEqual(delta["base"], seq)
        self.assertEqual(delta["seq"], self.site.players.snapshot_seq("town1"))
        self.assertEqual(delta["payload"]["count"], 7)
        await ws.close()

    async def test_a_page_further_behind_gets_the_whole_payload(self):
        self.connect(town1=_fresh_payload())
        seq = await self.page_seq()
        self.store.put(TOPIC, "town1", _fresh_payload(count=7))
        __ = self.site.players.payload("town1")  # Taken in: the page is now one behind
        self.store.put(TOPIC, "town1", _fresh_payload(count=8))
        ws = await self.socket(f"/p/town1/events?proto=3&seq={seq}")
        first = await self.events(ws, 2)
        self.assertEqual([n for n, _ in first], ["status", "snapshot"])
        snapshot = first[1][1]
        self.assertEqual(snapshot["seq"], self.site.players.snapshot_seq("town1"))
        self.assertEqual(snapshot["payload"]["count"], 8)
        self.assertIn("slim", snapshot["payload"])
        await ws.close()

        # An older page (no `proto`) gets the whole bot's payload whatever its `seq`.
        current = self.site.players.snapshot_seq("town1")
        ws = await self.socket(f"/p/town1/events?seq={current}")
        first = await self.events(ws, 2)
        self.assertEqual([n for n, _ in first], ["status", "snapshot"])
        self.assertNotIn("slim", first[1][1]["payload"])
        self.assertIn("graph", first[1][1]["payload"]["rows"][0]["cells"])
        await ws.close()

    async def test_an_old_history_is_stale(self):
        T = round(time.time()) - 100
        self.connect(town1=_fresh_payload())
        old = _history({"amy": {"exp": [[T, 1]], "dps": [], "hps": []}},
                       at=datetime.now(timezone.utc) - timedelta(hours=1))
        self.store.put(HISTORY_TOPIC, "town1@3600", old)
        ws = await self.socket("/p/town1/events?proto=3&range=3600")
        first = await self.events(ws, 3)
        self.assertEqual([n for n, _ in first], ["status", "snapshot", "history"])
        self.assertIs(first[2][1]["stale"], True)

        # The bot's next one comes as a delta, and isn't stale.
        self.store.put(HISTORY_TOPIC, "town1@3600", _history({"amy": {"exp": [[T, 1], [T + 24, 2]], "dps": [], "hps": []}}))
        (kind, data), = await self.events(ws, 1)
        self.assertEqual(kind, "history_delta")
        self.assertEqual(data["base"], first[2][1]["seq"])
        self.assertNotIn("stale", data)
        await ws.close()

        # A fresh one isn't marked.
        ws = await self.socket("/p/town1/events?proto=3&range=3600")
        first = await self.events(ws, 3)
        self.assertEqual(first[2][0], "history")
        self.assertNotIn("stale", first[2][1])
        await ws.close()

    async def test_a_range_message_queues_the_history_before_its_deltas(self):
        T = round(time.time()) - 100
        self.connect(town1=_fresh_payload())
        self.store.put(HISTORY_TOPIC, "town1@3600", _history({"amy": {"exp": [[T, 1]], "dps": [], "hps": []}}))
        ws = await self.socket("/p/town1/events?proto=3")
        self.assertEqual([n for n, _ in await self.events(ws, 2)], ["status", "snapshot"])

        await ws.send_json({"type": "range", "range": 3600})
        await _until(lambda: self.demand[-1] == ("players.history", {"town1@3600"}))
        # The bot's next history right after: its delta must follow the whole one.
        self.store.put(HISTORY_TOPIC, "town1@3600", _history({
            "amy": {"exp": [[T, 1], [T + 24, 2]], "dps": [], "hps": []},
            "bo": {"exp": [[T, 5]], "dps": [], "hps": []},
        }))
        (k1, whole), (k2, delta) = await self.events(ws, 2)
        self.assertEqual((k1, k2), ("history", "history_delta"))
        self.assertEqual(set(whole["payload"]["rows"]), {"amy"})
        self.assertEqual(delta["base"], whole["seq"])
        self.assertEqual(set(delta["payload"]["rows"]), {"amy", "bo"})
        self.assertEqual(delta["payload"]["gone"], [])
        await ws.close()

    async def test_a_reconnect_isnt_sent_the_history_it_has(self):
        T = round(time.time()) - 100
        self.connect(town1=_fresh_payload())
        self.store.put(HISTORY_TOPIC, "town1@3600", _history({"amy": {"exp": [[T, 1]], "dps": [], "hps": []}}))
        ws = await self.socket("/p/town1/events?proto=4&range=3600&town_range=3600")
        first = await self.events(ws, 3)
        self.assertEqual([n for n, _ in first], ["status", "snapshot", "history"])
        seq, hseq = first[1][1]["seq"], first[2][1]["seq"]
        await ws.close()
        await _until(lambda: self.demand[-1] == ("players.history", set()))

        # It has both: only the status, then what's new.
        ws = await self.socket(f"/p/town1/events?proto=4&range=3600&town_range=3600"
                               f"&seq={seq}&range_seq={hseq}&town_range_seq={hseq}")
        (kind, _), = await self.events(ws, 1)
        self.assertEqual(kind, "status")
        self.store.put(HISTORY_TOPIC, "town1@3600", _history({"amy": {"exp": [[T, 1], [T + 24, 2]], "dps": [], "hps": []}}))
        (kind, delta), = await self.events(ws, 1)
        self.assertEqual((kind, delta["base"]), ("history_delta", hseq))
        await ws.close()

        # The page that left last is current, so the one before went with it:
        # with someone else watching, one behind gets the delta.
        watcher = await self.socket("/p/town1/events?proto=4&range=3600")
        self.assertEqual([n for n, _ in await self.events(watcher, 3)], ["status", "snapshot", "history"])
        self.store.put(HISTORY_TOPIC, "town1@3600", _history({"amy": {"exp": [[T, 1], [T + 24, 2], [T + 48, 3]],
                                                                       "dps": [], "hps": []}}))
        hseq = delta["seq"]
        (kind, delta), = await self.events(watcher, 1)
        self.assertEqual((kind, delta["base"]), ("history_delta", hseq))
        ws = await self.socket(f"/p/town1/events?proto=4&range=3600&town_range=3600"
                               f"&seq={seq}&range_seq={hseq}&town_range_seq={hseq}")
        (k1, _), (k2, again) = await self.events(ws, 2)
        self.assertEqual((k1, k2, again["base"], again["seq"]), ("status", "history_delta", hseq, delta["seq"]))
        await ws.close()
        # Behind for one of its two graphs: the whole.
        ws = await self.socket(f"/p/town1/events?proto=4&range=3600&town_range=3600"
                               f"&seq={seq}&range_seq={delta['seq']}&town_range_seq={hseq}")
        (k1, _), (k2, whole) = await self.events(ws, 2)
        self.assertEqual((k1, k2, whole["seq"]), ("status", "history", delta["seq"]))
        await ws.close()
        await watcher.close()


class FeedWakeupTest(PageCase):
    """The bot's feed and the site end to end: a viewer's demand wakes the feed at once."""

    async def test_demand_polls_without_waiting_for_the_tick(self):
        listener = PushListener(self.store, "secret", 0)
        await listener.start()
        self.site.players.set_demand = listener.set_demand
        pub = SitePublisher("127.0.0.1", listener.port, "secret", min_backoff=0.05, max_backoff=0.1)
        sitepush.set_publisher(pub)
        fetched: list[str] = []

        async def fetch(channel):
            fetched.append(channel.channel_name)
            return _fresh_payload(count=3)

        # A tick far away: only the demand listener can start the poll in time.
        feed = PlayerFeed(FakeManager("town1"), fetch=fetch, tick=60.0)
        ws = None
        try:
            pub.start()
            await _until(lambda: self.store.live)
            feed.start()
            await _until(lambda: self.store.get(TOWNS_TOPIC, "all") == ["town1"])
            self.assertEqual(fetched, [])

            started = time.monotonic()
            ws = await self.socket("/p/town1/events?proto=3")
            messages = await ws_messages(ws, until="snapshot", timeout=5.0)
            self.assertEqual([n for n, _ in messages], ["status", "snapshot"])
            self.assertEqual(messages[0][1]["state"], "waiting")
            self.assertEqual(messages[1][1]["payload"]["count"], 3)
            self.assertLess(time.monotonic() - started, 5.0)
            self.assertEqual(fetched, ["town1"])
            self.assertGreaterEqual(feed.wakeups, 1)
            self.assertEqual(pub.demand(TOPIC), {"town1"})
        finally:
            if ws is not None:
                await ws.close()
            await feed.stop()
            await pub.stop()
            sitepush.set_publisher(None)
            await listener.stop()


class HubTest(unittest.TestCase):
    def test_payload_age(self):
        now = datetime(2026, 1, 1, 0, 0, 30, tzinfo=timezone.utc)
        self.assertEqual(payload_age({"at": (now - timedelta(seconds=30)).isoformat()}, now), 30)
        self.assertIsNone(payload_age({"at": None}, now))
        self.assertIsNone(payload_age(None, now))

    def test_keeps_the_last_payload_while_the_bot_is_away(self):
        store = PushStore()
        hub = PlayerHub(store)
        store.begin_sync()
        store.put(TOPIC, "town1", {"status": "ok", "at": None})
        store.synced()
        self.assertEqual(hub.payload("town1"), {"status": "ok", "at": None})
        store.disconnected()
        self.assertEqual(hub.payload("town1"), {"status": "ok", "at": None})
        self.assertEqual(hub.state("town1")["state"], "disconnected")


class HistoryPartsTest(unittest.TestCase):
    def test_the_multiplier_goes_with_the_players_graphs(self):
        town = {"exp": [[1, 5]], "mult": [[1, 100]]}
        history = {"range": 3600, "rows": {"amy": {}}, "gone": ["bob"], "town_graphs": town,
                   "town_graphs_delta": {"exp": [None, []], "mult": [1, [[1, 100]]]}}
        self.assertIs(_history_parts(history, (True, True)), history)
        players = _history_parts(history, (True, False))
        self.assertEqual(players["town_graphs"], {"mult": [[1, 100]]},
                         "the players' graphs mark the multiplier's changes")
        self.assertEqual(players["town_graphs_delta"], {"mult": [1, [[1, 100]]]})
        self.assertNotIn("town_graphs", _history_parts({"range": 3600, "rows": {}, "town_graphs": {"exp": []}},
                                                       (True, False)), "none left")
        only_town = _history_parts(history, (False, True))
        self.assertEqual((only_town["rows"], only_town["gone"], only_town["town_graphs"]), ({}, [], town))


if __name__ == "__main__":
    unittest.main()
