"""Run with: python -m unittest tests.test_ravenfall_loc"""

import unittest

from bot.ravenfallloc import Match, RavenfallLocalization, decode_obscured, round_skill_bonuses


class RoundSkillBonusesTest(unittest.TestCase):
    def test_rounds_float_noise(self):
        self.assertEqual(
            round_skill_bonuses("Healing 1 [+0.42000002] (0%)"),
            "Healing 1 [+0.42] (0%)",
        )

    def test_rounds_every_bonus_in_a_stats_list(self):
        self.assertEqual(
            round_skill_bonuses("Attack 1 (0%), Woodcutting 527 [+36.89] (63%), Ranged 1 [+0.28000003] (0%), "),
            "Attack 1 (0%), Woodcutting 527 [+36.89] (63%), Ranged 1 [+0.28] (0%), ",
        )

    def test_drops_trailing_zeros(self):
        self.assertEqual(round_skill_bonuses("[+3.100001]"), "[+3.1]")
        self.assertEqual(round_skill_bonuses("[+4.0000001]"), "[+4]")

    def test_leaves_whole_bonuses_and_other_text_alone(self):
        for text in ("Mining 608 [+36] (37%)", "Cost 1.23456 coins", "[+abc]"):
            self.assertEqual(round_skill_bonuses(text), text)


class DecodeObscuredTest(unittest.TestCase):
    def test_int_split_from_a_tame_reply(self):
        # !tame bunny at Taming 26: the game sent player.Stats.Taming.Level as its ObscuredIntSplit
        level = {"a": -900230815, "b": 900230841, "c": -34636909, "s": 2007405262, "i": True, "oc": 7, "or": 18}
        self.assertEqual(decode_obscured(level), 26)

    def test_int_split_wraps_like_csharp(self):
        # partB = value - partA in unchecked int arithmetic, so the sum overflows back
        self.assertEqual(decode_obscured({"a": 2**31 - 5, "b": -(2**31) + 15, "c": 0, "s": 1, "i": True, "oc": 0, "or": 4}), 10)
        self.assertEqual(decode_obscured({"a": 2**31 - 1, "b": 11, "c": 0, "s": 1, "i": True, "oc": 0, "or": 4}), -(2**31) + 10)

    def test_long_split(self):
        a = 7_000_000_000_000_000_000
        self.assertEqual(decode_obscured({"a": a, "b": 123 - a, "c": 0, "s": 1, "i": True, "oc": 0, "or": 4}), 123)

    def test_float_split(self):
        import struct
        bits = struct.unpack("<i", struct.pack("<f", 1.5))[0]
        key, a = 0x1234567, -0x7654321
        arg = {"a": a, "b": bits ^ key ^ a, "k": key, "c": 0, "s": 1, "i": True, "oc": 0, "or": 4}
        self.assertEqual(decode_obscured(arg), 1.5)

    def test_leaves_other_args_alone(self):
        for arg in (26, "26", None, {"a": 1, "b": 2}, {"a": 1, "b": 2, "c": 0, "s": 1, "i": True, "oc": 0, "or": 4, "x": 1}):
            self.assertEqual(decode_obscured(arg), arg)


class DefinitionMatchingTest(unittest.TestCase):
    def test_placeholder_braces_are_kept_in_regex_definitions(self):
        match = Match("k", "You have successfully {{term}} {quantity} {itemName}")
        self.assertIsNotNone(
            match.regex.match("You have successfully crafted {quantity} {itemName}")
        )

    def test_logged_strings_are_identified(self):
        loc = RavenfallLocalization("data/definitions.yaml")
        for text, key in [
            ("Victorious!! The dungeon boss was slain and yielded {itemCount} item treasures!", "dungeon_finished_with_treasure"),
            ("You have successfully cooked {quantity} {itemName}", "produce_success"),
            ("Quest taken: {quest}. Reward: {reward}.", "quest_taken"),
            ("Increased Healing Power +40% (00:09:55), Increased Experience Gain +12% (00:02:49)", "stat_boosts"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(loc.identify_string(text).key, key)

    def test_strings_reworded_in_0_9_7_are_identified(self):
        loc = RavenfallLocalization("data/definitions.yaml")
        for text, key in [
            # equip_stats has the same text, and the last definition wins.
            ("{armorPower} Armor, {weaponPower} Melee Power, {weaponAim} Melee Accuracy, {magicPower} Magic/Healing Power, "
             "{magicAim} Magic Accuracy, {rangedPower} Ranged Power, {rangedAim} Ranged Accuracy", "equip_stats_format"),
            ("Your ongoing crafting has been canceled.", "craft_cancel"),
            ("Your ongoing brewing has been canceled.", "brew_cancel"),
            ("Your ongoing cooking has been canceled.", "cook_cancel"),
            ("{skill} is not a combat skill for raids and dungeons. Use attack, defense, strength, all, ranged, magic or healing.", "invalid_skill"),
            # The older wording still matches.
            ("Your ongoing cooking has been cancelled.", "cook_cancel"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(loc.identify_string(text).key, key)


if __name__ == "__main__":
    unittest.main()
