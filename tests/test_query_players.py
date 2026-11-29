"""Run with: python -m unittest tests.test_query_players"""

import unittest

from ravenpy import Islands, Skills

from bot.ravenfall import Character, is_away


def _row(**over):
    stat = {"level": 50, "currentvalue": 50, "maxlevel": 50, "experience": 0.0}
    stats = {name: dict(stat) for name in (
        "attack", "defense", "strength", "health", "woodcutting", "fishing", "mining",
        "crafting", "cooking", "farming", "slayer", "magic", "ranged", "sailing",
        "healing", "gathering", "alchemy", "taming",
    )}
    stats["combatlevel"] = 50
    row = {
        "id": "1", "name": "someone", "training": "None", "taskargument": None,
        "island": "Home", "sailing": False, "resting": False, "restedtime": 0.0,
        "inarena": False, "induel": False, "indungeon": False, "inraid": False,
        "coins": 0, "commandidletime": 0.0, "stats": stats,
    }
    row.update(over)
    return row


class QueryPlayerTest(unittest.TestCase):
    def test_taming_is_read(self):
        row = _row()
        row["stats"]["taming"] = {"level": 12, "currentvalue": 12, "maxlevel": 12, "experience": 5.0}
        char = Character(row)
        self.assertEqual(char.get_skill(Skills.Taming).level, 12)

    def test_games_before_taming_still_parse(self):
        row = _row()
        del row["stats"]["taming"]
        self.assertEqual(Character(row).taming.level, 1)

    def test_tower_island(self):
        char = Character(_row(island="Tower"))
        self.assertEqual(char.island, Islands.Tower)
        self.assertFalse(char.in_tower)

    def test_inside_the_tower_is_not_sailing(self):
        row = _row(island="", training="Mining", taskargument="mining")
        self.assertTrue(is_away(row))
        char = Character(row)
        self.assertTrue(char.in_tower)
        self.assertEqual(char.training, Skills.Mining)

        idle = Character(_row(island=""))
        self.assertTrue(idle.in_tower)
        self.assertIsNone(idle.training)

    def test_dungeon_is_away_but_not_the_tower(self):
        char = Character(_row(island="", indungeon=True))
        self.assertTrue(char.is_away)
        self.assertFalse(char.in_tower)

    def test_ferry_is_sailing(self):
        row = _row(island="", sailing=True)
        self.assertFalse(is_away(row))
        char = Character(row)
        self.assertFalse(char.in_tower)
        self.assertEqual(char.training, Skills.Sailing)


if __name__ == "__main__":
    unittest.main()
