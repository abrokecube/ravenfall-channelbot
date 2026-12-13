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


def _v0983_row(**over):
    """A row from v0.9.8.3a, with the tower, Ravebridge, clan, pet and combat columns."""
    row = _row(
        away="", intower=False, intowertown=False, towerfloor=0, inravebridge=False,
        title="", clan="", pet={"name": "", "species": "", "level": 0}, pets=0,
        combat={"dps": 0.0, "hps": 0.0, "totaldamage": 0, "totalhealing": 0,
                "biggesthit": 0, "biggestheal": 0, "kills": 0},
    )
    row.update(over)
    return row


class QueryPlayerV0983Test(unittest.TestCase):
    def test_new_columns_are_read(self):
        char = Character(_v0983_row(
            island="", away="Tower", intower=True, towerfloor=3, title="the Brave", clan="Ravens",
            pet={"name": "Rex", "species": "Wolf", "level": 12}, pets=2,
            combat={"dps": 123.4, "hps": 0.0, "totaldamage": 5000, "totalhealing": 10,
                    "biggesthit": 900, "biggestheal": 5, "kills": 7},
        ))
        self.assertTrue(char.has_tower_columns)
        self.assertTrue(char.in_tower)
        self.assertFalse(char.in_tower_town)
        self.assertEqual(char.tower_floor, 3)
        self.assertEqual(char.tower_part, 0)
        self.assertEqual((char.title, char.clan), ("the Brave", "Ravens"))
        self.assertEqual((char.pet_name, char.pet_species, char.pet_level, char.pet_count), ("Rex", "Wolf", 12, 2))
        self.assertAlmostEqual(char.dps, 123.4)
        self.assertEqual((char.total_damage, char.biggest_hit, char.kills), (5000, 900, 7))

    def test_old_rows_have_empty_defaults(self):
        char = Character(_row())
        self.assertFalse(char.has_tower_columns)
        self.assertEqual((char.tower_floor, char.clan, char.pet_species, char.dps), (0, "", "", 0.0))

    def test_v0984_tower_and_auto_join_columns(self):
        char = Character(_v0983_row(
            island="", away="Tower", intower=True, towerfloor=2, towerpart=4, towerstep=9,
            autojoin={"dungeon": 3, "raid": -1, "tower": True, "rest": False},
        ))
        self.assertEqual((char.tower_floor, char.tower_part, char.tower_step), (2, 4, 9))
        self.assertEqual((char.auto_raid, char.auto_dungeon, char.auto_tower, char.auto_rest), (-1, 3, True, False))
        town = Character(_v0983_row(island="", away="Tower", intower=True, intowertown=True,
                                    towertown="Mossgate", towertownfloor=2))
        self.assertEqual((town.tower_town, town.tower_town_band), ("Mossgate", 2))

    def test_rows_without_auto_join_columns_read_as_off(self):
        char = Character(_v0983_row())
        self.assertEqual((char.auto_raid, char.auto_dungeon, char.auto_tower, char.auto_rest), (0, 0, False, False))

    def test_tower_column_wins_over_the_guess(self):
        # Off every island but the game says not in the tower: a dungeon.
        char = Character(_v0983_row(island="", away="Dungeon", indungeon=False))
        self.assertTrue(char.in_dungeon)
        self.assertFalse(char.in_tower)

    def test_tower_town(self):
        char = Character(_v0983_row(island="", away="Tower", intower=True, intowertown=True))
        self.assertTrue(char.in_tower)
        self.assertTrue(char.in_tower_town)

    def test_place_text(self):
        self.assertEqual(Character(_v0983_row(island="", away="Tower", intower=True, towerfloor=3)).place_text(),
                         "on tower floor 3")
        self.assertEqual(Character(_v0983_row(island="", away="Tower", intower=True, intowertown=True)).place_text(),
                         "in the tower town")
        # v0.9.8.4a: the part and the tower town's name
        self.assertEqual(Character(_v0983_row(island="", away="Tower", intower=True, towerfloor=3,
                                              towerpart=2)).place_text(), "on tower floor 3, part 2")
        self.assertEqual(Character(_v0983_row(island="", away="Tower", intower=True, intowertown=True,
                                              towertown="Rimeholt")).place_text(),
                         "in Rimeholt, the tower town")
        self.assertEqual(Character(_v0983_row(inravebridge=True)).place_text(), "on Ravebridge")
        self.assertEqual(Character(_v0983_row(island="", away="Dungeon")).place_text(), "in a dungeon")
        self.assertEqual(Character(_v0983_row(resting=True)).place_text(), "in the onsen")
        self.assertEqual(Character(_v0983_row()).place_text(), "")

    def test_combat_text(self):
        char = Character(_v0983_row(combat={
            "dps": 1234.4, "hps": 0.0, "totaldamage": 5_600_000, "totalhealing": 0,
            "biggesthit": 3400, "biggestheal": 0, "kills": 42}))
        self.assertEqual(char.combat_text(), "1,234 DPS • Session: 5.6M damage, 42 kills, biggest hit 3,400")
        self.assertEqual(Character(_v0983_row()).combat_text(), "")
        self.assertEqual(Character(_row()).combat_text(), "")

    def test_short_number(self):
        from bot.ravenfall import short_number
        self.assertEqual([short_number(n) for n in (950, 9_999, 12_345, 999_999, 4_560_000, 7.89e9)],
                         ["950", "9,999", "12.3K", "1M", "4.56M", "7.89B"])

    def test_away_column_decides_is_away(self):
        self.assertFalse(is_away(_v0983_row(island="", away="")))
        self.assertTrue(is_away(_v0983_row(island="", away="Tower")))


if __name__ == "__main__":
    unittest.main()
