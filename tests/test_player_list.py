"""Run with: python -m unittest tests.test_player_list"""

import unittest
from datetime import datetime, timezone

from bot import playerlist
from bot.commands.converters import ChoiceList
from bot.commands.exceptions import ArgumentConversionError
from bot.ravenfall import Character
from test_query_players import _row, _v0983_row
from utils.markdown import md_escape, md_table

# The graphs beyond EXP, DPS, HPS and state, all empty (`playerlist.EXTRA_SERIES_POINTS`).
NO_EXTRA = {"coins": [], "kills": [], "rest": [], "level": []}

NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
MULT = {"multiplier": 1, "timeleft": 0, "eventname": ""}
VILLAGE = {"boost": "Mining 20%"}


def _render(rows, series=None, **kwargs):
    chars = [Character(r) for r in rows]
    kwargs.setdefault("total_count", len(chars))
    return playerlist.render_player_list(
        "town1", chars, series or {}, multiplier=MULT, village=VILLAGE,
        event_text="No active event.", now=NOW, **kwargs,
    )


def _header(paste: str) -> str:
    return next(l for l in paste.splitlines() if l.startswith("A USER NAME"))


def _groups(paste: str) -> list[str]:
    return [l.removesuffix(" --- -- -- - -") for l in paste.splitlines() if l.endswith(" --- -- -- - -")]


class ChoiceListTest(unittest.IsolatedAsyncioTestCase):
    async def test_order_aliases_and_duplicates(self):
        conv = ChoiceList(playerlist.COLUMN_CHOICES)
        self.assertEqual(await conv.convert(None, None, "pets, CL,xp,pet"), ["pet", "level", "exprate"])

    async def test_invalid(self):
        conv = ChoiceList(playerlist.COLUMN_CHOICES)
        for arg in ("pet,nope", "username", ","):
            with self.subTest(arg), self.assertRaises(ArgumentConversionError):
                await conv.convert(None, None, arg)


class MarkdownTest(unittest.TestCase):
    def test_escape(self):
        self.assertEqual(md_escape("some_name*x"), r"some\_name\*x")

    def test_table_alignment_and_pipes(self):
        text = md_table(["A", "B"], [["x|y", 1]], align="lr")
        self.assertEqual(text.splitlines(), ["| A | B |", "|---|---:|", r"| x\|y | 1 |"])

    def test_table_without_alignment_is_unchanged(self):
        self.assertEqual(md_table(["A"], [["b"]]).splitlines()[1], "|---|")


class TowerPlaceTest(unittest.TestCase):
    def test_formats(self):
        cases = [
            (dict(intower=True, intowertown=True), "tower town"),
            (dict(intower=True, towerfloor=2), "tower F2"),
            (dict(intower=True, towerfloor=2, towerpart=4), "tower 2-4"),
        ]
        for over, expected in cases:
            with self.subTest(expected):
                char = Character(_v0983_row(island="", away="Tower", **over))
                self.assertEqual(playerlist.status_text(char), expected)

    def test_old_game_guess(self):
        self.assertEqual(playerlist.status_text(Character(_row(island=""))), "tower")


class TowerSummaryTest(unittest.TestCase):
    def test_fight(self):
        tower = {"phase": "Fight", "floor": 2, "part": 4, "secondsleft": 0, "playersonfloors": 5,
                 "playersintown": 3, "boss": {"maxhealth": 1000, "healthpercent": 0.45}}
        self.assertEqual(playerlist.tower_summary(tower),
                         "floor 2, part 4 (fight, boss 45%) · 5 on floors · 3 in town")

    def test_no_climb(self):
        self.assertEqual(playerlist.tower_summary({"phase": "Closed", "floor": 2, "part": 1}), "")
        self.assertEqual(playerlist.tower_summary(None), "")


class RenderTest(unittest.TestCase):
    def test_old_game_has_no_new_columns(self):
        paste = _render([_row(name="a_b")])
        header = _header(paste)
        self.assertTrue(header.startswith("A USER NAME"))
        for col in ("C.LEVEL", "STATUS", "ISLAND", "RstTIME", "COINS", "XP RATE", "GRAPH (10min)", "TRAINING SKILL"):
            self.assertIn(col, header)
        for col in ("DPS", "CLAN", "PET", "TITLE"):
            self.assertNotIn(col, header)
        self.assertIn("a_b", paste)
        self.assertNotIn("Tower:", paste)
        self.assertNotIn("|", paste)

    def test_new_columns_show_when_filled(self):
        paste = _render([
            _v0983_row(name="one", clan="Ravens", combat={"dps": 50.0, "hps": 0.0}),
            _v0983_row(name="two", id="2", pet={"name": "Rex", "species": "Wolf", "level": 3}),
        ])
        header = _header(paste)
        for col in ("DPS", "CLAN"):
            self.assertIn(col, header)
        # Pet and title are opt in.
        self.assertNotIn("PET", header)
        self.assertNotIn("TITLE", header)
        self.assertNotIn("Rex (Wolf Lv3)", paste)

    def test_sort_adds_its_hidden_column(self):
        rows = [_v0983_row(name="two", id="2", pet={"name": "Rex", "species": "Wolf", "level": 3})]
        paste = _render(rows, sort_by="pet")
        self.assertIn("PET", _header(paste))
        self.assertIn("Rex (Wolf Lv3)", paste)
        # Shown at its usual place, after CLAN's spot and before XP RATE.
        header = _header(paste)
        self.assertLess(header.index("COINS"), header.index("PET"))
        self.assertLess(header.index("PET"), header.index("XP RATE"))

    def test_columns_in_given_order_only(self):
        rows = [_v0983_row(name="one", clan="Ravens", pet={"name": "Rex", "species": "Wolf", "level": 3})]
        paste = _render(rows, columns=["pet", "level", "graph"])
        header = _header(paste)
        names = ["USER NAME", "PET", "C.LEVEL", "GRAPH (10min)"]
        positions = [header.index(n) for n in names]
        self.assertEqual(positions, sorted(positions))
        for col in ("STATUS", "ISLAND", "RstTIME", "COINS", "CLAN", "DPS", "TITLE", "XP RATE", "TRAINING SKILL"):
            self.assertNotIn(col, header)

    def test_columns_show_when_empty_and_skip_sort_column(self):
        paste = _render([_v0983_row(name="one")], columns=["title", "coins"], sort_by="pet")
        header = _header(paste)
        self.assertIn("TITLE", header)
        self.assertNotIn("PET", header)

    def test_training_first_still_lines_up(self):
        row = _row(name="one", training="Mining", taskargument="mining", island="Home")
        paste = _render([row, _row(name="two", id="2")], columns=["training", "exprate"])
        header = _header(paste)
        self.assertLess(header.index("TRAINING SKILL"), header.index("XP RATE"))
        end = header.index("XP RATE") + len("XP RATE")
        rows = [l for l in paste.splitlines() if l[2:5] in ("one", "two")]
        self.assertEqual(len(rows), 2)
        for r in rows:
            self.assertEqual(r[end - len("exp/h"):end], "exp/h")

    def test_exp_rate_is_per_hour(self):
        # The series is EXP/second: 7,548/s is 27,172,800/h.
        paste = _render([_row(name="one", id="1")], {"1": [[0, 7548.0]]}, columns=["exprate"])
        self.assertIn("27,172,800 exp/h", paste)
        self.assertEqual(playerlist.exp_rate_text(None), "0 exp/h")

    def test_dots_are_spaced_and_line_up(self):
        paste = _render([_row(name="a"), _row(name="longer_name", id="2")])
        rows = [l for l in paste.splitlines() if l[2:].startswith(("a ", "longer_name "))]
        self.assertEqual(len(rows), 2)
        for r in rows:
            self.assertNotIn("..", r)
        # Every dot sits on an even column.
        for r in rows:
            self.assertTrue(all(i % 2 == 0 for i, ch in enumerate(r) if ch == "."), r)

    def test_dot_fill(self):
        self.assertEqual(playerlist.dot_fill("a          b"), "a . . . .  b")
        self.assertEqual(playerlist.dot_fill("ab         c"), "ab  . . .  c")
        self.assertEqual(playerlist.dot_fill("a  b"), "a  b")

    def test_rows_line_up_with_header(self):
        paste = _render([
            _v0983_row(name="one", id="1", clan="A much longer clan name"),
            _v0983_row(name="two", id="2", clan="B"),
        ])
        lines = paste.splitlines()
        header = _header(paste)
        rows = [l for l in lines if l[2:5] in ("one", "two")]
        self.assertEqual(len(rows), 2)
        # XP RATE is right aligned, so every rate ends where the header does.
        end = header.index("XP RATE") + len("XP RATE")
        for r in rows:
            self.assertEqual(r[end - len("exp/h"):end], "exp/h")

    def test_group_by_island_puts_tower_floors_after_tower_town(self):
        paste = _render([
            _v0983_row(name="a", id="1", island="", away="Tower", intower=True, towerfloor=3),
            _v0983_row(name="b", id="2", island="", away="Tower", intower=True, intowertown=True),
            _v0983_row(name="c", id="3", island="Home"),
            _v0983_row(name="d", id="4", island="", away="Tower", intower=True, towerfloor=1),
        ], group_by="island")
        self.assertEqual(_groups(paste), ["Home (1)", "Tower town (1)", "Tower floor 1 (1)", "Tower floor 3 (1)"])
        self.assertIn("tower F3", paste)

    def test_group_by_clan(self):
        paste = _render([
            _v0983_row(name="a", id="1", clan="Zeta"),
            _v0983_row(name="b", id="2"),
            _v0983_row(name="c", id="3", clan="alpha"),
        ], group_by="clan")
        self.assertEqual(_groups(paste), ["alpha (1)", "Zeta (1)", "No clan (1)"])

    def test_required_actions(self):
        row = _row(name="idle", training="Mining", taskargument="mining", island="Home")
        row["stats"]["mining"] = {"level": 500, "currentvalue": 500, "maxlevel": 500, "experience": 0.0}
        series = {"1": [[t, 0.0] for t in range(20)]}
        paste = _render([row], series)
        self.assertIn("Required actions for characters:", paste)
        self.assertIn("Not earning exp", paste)
        self.assertTrue(any(l.startswith("x idle") for l in paste.splitlines()))

    def test_no_series_is_not_flagged(self):
        paste = _render([_row(training="Mining", taskargument="mining", island="Home")])
        self.assertNotIn("Not earning exp", paste)

    def test_filtered_header_and_footer(self):
        paste = _render([_row()], total_count=3)
        self.assertTrue(paste.startswith("Player info for town1 (filtered) (as of "))
        self.assertTrue(paste.rstrip().endswith("1/3 player total"))

    def test_sort_by_dps(self):
        chars = [Character(_v0983_row(name=n, id=n, combat={"dps": d})) for n, d in (("a", 1.0), ("b", 9.0))]
        self.assertEqual([c.user_name for c in playerlist.sort_players(chars, "dps", {})], ["b", "a"])


class ZeroGraphsTest(unittest.TestCase):
    """DPS and HPS graphs that stay at 0 are sent as []; EXP keeps its zeros."""

    def setUp(self):
        self.now = NOW.timestamp()
        self.n = round(self.now)
        self.chars = [Character(_v0983_row(name=n, id=n)) for n in ("a", "b")]
        t = self.now
        self.zeros = [[t - 40, 0.0], [t - 20, 0.0], [t, 0.0]]
        self.some = [[t - 40, 0.0], [t - 20, 5.0], [t, 0.0]]

    def test_state_points_are_exact(self):
        # Gate on Mangrove training Ranged: rounding to 3 figures would make it another state.
        code = 8 * 1024 + 8 * 32 + 13
        t = self.now
        self.assertEqual(playerlist.state_points([[t - 700, 1.0], [t - 20, float(code)], [t, 0.0]], t),
                         [[self.n - 20, code], [self.n, 0]], "the 10 minute window")
        payload = playerlist.build_player_payload(
            "town1", self.chars, {}, multiplier=MULT, village=VILLAGE, event_text="", now=NOW,
            state_series={"a": [[t, float(code)]]})
        rows = {r["name"]: r["series"]["state"] for r in payload["rows"]}
        self.assertEqual(rows, {"a": [[self.n, code]], "b": []})
        h = playerlist.build_history_payload(
            self.chars, {}, {}, {}, range_s=3600, step=24, now=NOW, state_series={"b": [[t, float(code)]]})
        self.assertEqual(h["rows"], {"b": {"exp": [], "dps": [], "hps": [], "state": [[self.n, code]], **NO_EXTRA}},
                         "a state alone makes a row")

    def test_nonzero_points(self):
        self.assertEqual(playerlist.nonzero_points([]), [])
        self.assertEqual(playerlist.nonzero_points([[1, 0], [2, 0]]), [])
        self.assertEqual(playerlist.nonzero_points([[1, 0], [2, -1]]), [[1, 0], [2, -1]])

    def test_player_payload(self):
        payload = playerlist.build_player_payload(
            "town1", self.chars, {"a": self.zeros, "b": self.zeros},
            multiplier=MULT, village=VILLAGE, event_text="No active event.", now=NOW,
            dps_series={"a": self.zeros, "b": self.some}, hps_series={"a": self.zeros, "b": self.zeros},
        )
        self.assertEqual(payload["v"], 2)
        rows = {r["name"]: r["series"] for r in payload["rows"]}
        n = self.n
        zero_exp = [[n - 40, 0], [n - 20, 0], [n, 0]]
        self.assertEqual(rows["a"], {"exp": zero_exp, "dps": [], "hps": [], "state": [], **NO_EXTRA})
        self.assertEqual(rows["b"], {"exp": zero_exp, "dps": [[n - 40, 0], [n - 20, 5], [n, 0]], "hps": [], "state": [], **NO_EXTRA})

    def test_history_payload(self):
        h = playerlist.build_history_payload(
            self.chars, {"b": self.zeros}, {"a": self.zeros, "b": self.some}, {"a": self.zeros},
            range_s=3600, step=24, now=NOW)
        n = self.n
        self.assertEqual(h["rows"], {
            "b": {"exp": [[n - 40, 0], [n - 20, 0], [n, 0]], "dps": [[n - 40, 0], [n - 20, 5], [n, 0]], "hps": [], "state": [], **NO_EXTRA},
        }, "a has only zero DPS and HPS: no graphs, no row")



class TownGraphsTest(unittest.TestCase):
    def test_town_points(self):
        now = 1_800_000_000
        t = [now - 40, now - 20, now]
        got = playerlist.town_points({
            "players": [[t[0], 10], [t[1], 12], [t[2], 12]],
            "place:Home": [[t[0], 6], [t[1], 6], [t[2], 7]],
            "place:Sailing": [[t[1], 2], [t[2], 2]],
            "place:Kyo": [[t[0], 0], [t[1], 0]],
            "skill:mining": [[t[2], 0]],
            "exp": [[now - 3600, 5], [t[2], 900]],
            "events": [[t[1], 0], [t[2], 3]],
        }, now)
        self.assertNotIn("place:Kyo", got, "a place at 0 throughout is left out")
        self.assertNotIn("skill:mining", got)
        self.assertEqual(got["exp"], [[t[2], 900.0]], "only the last 10 minutes")
        self.assertEqual(got["events"], [[t[1], 0], [t[2], 3]])
        self.assertEqual(got["place:Elsewhere"], [[t[0], 4.0], [t[1], 4.0], [t[2], 3.0]],
                         "the players on no island and not sailing")
        self.assertEqual(playerlist.town_points(None, now), {})

    def test_in_both_payloads(self):
        now = datetime.fromtimestamp(1_800_000_000, timezone.utc)
        town = {"players": [[1_800_000_000, 3]]}
        chars = [Character(_v0983_row(name="amy", id="a"))]
        page = playerlist.build_player_payload("town", chars, {}, multiplier={}, village={}, event_text="",
                                               town_series=town, now=now)
        self.assertEqual(page["town"], "town")
        self.assertEqual(page["town_graphs"], {"players": [[1_800_000_000, 3.0]]})
        history = playerlist.build_history_payload(chars, {}, {}, {}, range_s=3600, step=24, town_series=town,
                                                   now=now)
        self.assertEqual(history["town_graphs"], {"players": [[1_800_000_000, 3.0]]})

if __name__ == "__main__":
    unittest.main()
