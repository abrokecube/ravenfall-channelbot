"""Run with: python -m unittest tests.test_player_list"""

import unittest
from datetime import datetime, timezone

from bot import playerlist
from bot.ravenfall import Character
from test_query_players import _row, _v0983_row
from utils.markdown import md_escape, md_table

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


def _header(paste: str, first_cell: str = "Player") -> list[str]:
    line = next(l for l in paste.splitlines() if l.startswith(f"| {first_cell} |"))
    return [c.strip() for c in line.strip("|").split("|")]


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
        self.assertEqual(_header(paste), [
            "Player", "Lv", "Status", "Island", "Training", "XP/h", "Graph (10 min)", "Rested", "Coins",
        ])
        self.assertIn(r"| a\_b |", paste)
        self.assertNotIn("**Tower:**", paste)

    def test_new_columns_show_when_filled(self):
        paste = _render([
            _v0983_row(name="one", clan="Ravens", combat={"dps": 50.0, "hps": 0.0}),
            _v0983_row(name="two", id="2", pet={"name": "Rex", "species": "Wolf", "level": 3}),
        ])
        header = _header(paste)
        for col in ("DPS", "Clan", "Pet"):
            self.assertIn(col, header)
        self.assertNotIn("Title", header)
        self.assertIn("Rex (Wolf Lv3)", paste)

    def test_number_columns_are_right_aligned(self):
        lines = _render([_row()]).splitlines()
        rule = lines[lines.index(next(l for l in lines if l.startswith("| Player |"))) + 1]
        self.assertEqual(rule, "|---|---:|---|---|---|---:|---|---:|---:|")

    def test_group_by_island_puts_tower_floors_after_tower_town(self):
        paste = _render([
            _v0983_row(name="a", id="1", island="", away="Tower", intower=True, towerfloor=3),
            _v0983_row(name="b", id="2", island="", away="Tower", intower=True, intowertown=True),
            _v0983_row(name="c", id="3", island="Home"),
            _v0983_row(name="d", id="4", island="", away="Tower", intower=True, towerfloor=1),
        ], group_by="island")
        headings = [l for l in paste.splitlines() if l.startswith("## ")]
        self.assertEqual(headings, ["## Home (1)", "## Tower town (1)", "## Tower floor 1 (1)", "## Tower floor 3 (1)"])

    def test_groups_share_columns(self):
        paste = _render([
            _v0983_row(name="a", id="1", clan="Ravens"),
            _v0983_row(name="b", id="2", island="Kyo"),
        ], group_by="island")
        headers = [l for l in paste.splitlines() if l.startswith("| Player |")]
        self.assertEqual(len(headers), 2)
        self.assertEqual(headers[0], headers[1])
        self.assertIn("Clan", _header(paste))

    def test_group_by_clan(self):
        paste = _render([
            _v0983_row(name="a", id="1", clan="Zeta"),
            _v0983_row(name="b", id="2"),
            _v0983_row(name="c", id="3", clan="alpha"),
        ], group_by="clan")
        headings = [l for l in paste.splitlines() if l.startswith("## ")]
        self.assertEqual(headings, ["## alpha (1)", "## Zeta (1)", "## No clan (1)"])

    def test_notes_column(self):
        row = _row(name="idle", training="Mining", taskargument="mining", island="Home")
        row["stats"]["mining"] = {"level": 500, "currentvalue": 500, "maxlevel": 500, "experience": 0.0}
        series = {"1": [[t, 0.0] for t in range(20)]}
        paste = _render([row], series)
        self.assertIn("Notes", _header(paste))
        self.assertIn("Not earning exp", paste)

    def test_no_series_is_not_flagged(self):
        paste = _render([_row(training="Mining", taskargument="mining", island="Home")])
        self.assertNotIn("Not earning exp", paste)

    def test_filtered_header_and_footer(self):
        paste = _render([_row()], total_count=3)
        self.assertIn("**Showing:** 1 of 3 players (filtered)", paste)
        self.assertTrue(paste.rstrip().endswith("1/3 player total"))

    def test_sort_by_dps(self):
        chars = [Character(_v0983_row(name=n, id=n, combat={"dps": d})) for n, d in (("a", 1.0), ("b", 9.0))]
        self.assertEqual([c.user_name for c in playerlist.sort_players(chars, "dps", {})], ["b", "a"])


if __name__ == "__main__":
    unittest.main()
