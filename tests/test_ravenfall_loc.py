"""Run with: python -m unittest tests.test_ravenfall_loc"""

import os
import tempfile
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


    def test_strings_of_0_9_8_3a_are_identified(self):
        loc = RavenfallLocalization("data/definitions.yaml")
        tower_help = loc.identify_string(
            "!tower joins the climb (or shows where it is). Inside: !tower info, !tower boss (when the part's objectives "
            "are done; the streamer or a moderator: !tower boss now skips the countdown), !tower climb (from the town to "
            "the next part), !tower town, !tower rest, !tower talk (name), !tower part 3 (you go to a cleared part to "
            "train; !tower 1-3 names the floor), !tower all part 3 (the climbing group goes; !tower all: back to the "
            "climb), !tower map, !tower leave (only you), !tower close (everyone). Beaten bosses come back: !tower boss "
            "on their part, !tower scroll (a Tower Boss Scroll calls one back now), !tower records (the fastest kills). "
            "!auto tower on: you go in whenever someone climbs. !tower skill magic: the skill you train in the tower.")
        self.assertEqual(tower_help.key, "tower_help")
        for text, key in [
            ("{name} is not a kind of weather. Try clear, fair, cloudy, overcast, rain, heavy rain or storm "
             "(and snow or blizzard in the winter festival).", "weather_unknown"),
            ("{name} is not a kind of weather. Try clear, fair, cloudy, overcast, rain, heavy rain or storm.", "weather_unknown"),
            ("Snow only falls during the winter festival, from December 1 to January 6.", "weather_snow_festival"),
            ("Splat! {target} takes {thrower}'s snowball right on the ear.", "snowball_hit"),
            ("{name} is on another island. Even you can't throw that far.", "snowball_too_far"),
            ("{skill} is not a combat skill for the tower. Use attack, defense, strength, all, ranged, magic or healing.",
             "tower_skill_not_found"),
            ("Your combat skill in the tower has been set to {skill}. When you leave, you go back to what you trained before.",
             "tower_skill_set"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(loc.identify_string(text).key, key)

    def test_strings_of_0_9_8_5a_are_identified(self):
        loc = RavenfallLocalization("data/definitions.yaml")
        info = (
            "The tower: floor {floor} of {floors}, part {part} of {parts}, {name} (made for combat level {level}, "
            "everyone synced to {sync} at most). Objectives: {quests}. {boss} Players in the tower: {players}. ")
        left = (
            "You leave the tower and go back to what you were doing. "
            "Auto tower leaves you out until the tower has emptied")
        for text, key in [
            # older games' wording too
            (info + "!tower to enter.", "tower_info"),
            (info + "{you}", "tower_info"),
            (left + ".", "tower_left_auto"),
            (left + " or a boss rush starts.", "tower_left_auto"),
            ("You are in the tower already, on floor {floor}, part {part}, {name}. {more} !tower leave takes you out.",
             "tower_here"),
            ("You are in a raid now, so you cannot enter the tower yet. Use !tower when it is over.",
             "tower_cannot_join_raid"),
            ("You're in the tower, on floor {floor} part {part} ({floorName}). Use !tower leave to go back.",
             "island_in_tower"),
            ("The village reached level {level}! It earned {coins} coins and {resources} each of wood, ore, fish and "
             "wheat, and can now build the {decor}.", "village_milestone"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(loc.identify_string(text).key, key)


class BrokenFilesTest(unittest.TestCase):
    GOOD_DEFS = "hello: 'Hello {name}!'\nscrolls: 'You have {{count:\\d+}} scrolls.'\n"
    GOOD_STRINGS = 'hello: "Hi {name}!"\n'
    BAD_YAML = 'hello: "unterminated\n  - : [\n'

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.defs_path = os.path.join(self.dir.name, "definitions.yaml")
        self.strings_path = os.path.join(self.dir.name, "strings.yaml")

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def assert_good_state(self, loc):
        self.assertEqual(loc.identify_string("Hello {name}!").key, "hello")
        self.assertEqual(loc.identify_string("You have 5 scrolls.").key, "scrolls")
        self.assertEqual(loc.translated_strings["hello"].strings, ["Hi {name}!"])

    def test_bad_files_at_startup_are_logged_not_raised(self):
        self.write(self.defs_path, self.BAD_YAML)
        self.write(self.strings_path, self.BAD_YAML)
        with self.assertLogs("bot.ravenfallloc", level="ERROR") as logs:
            loc = RavenfallLocalization(self.defs_path, self.strings_path)
        self.assertEqual(len(logs.records), 2)
        self.assertIsNone(loc.identify_string("Hello {name}!"))
        self.assertEqual(loc.translated_strings, {})
        self.assertTrue(loc.strings_dict)  # the bot's own default strings are still there

    def test_failed_reload_keeps_the_old_strings(self):
        self.write(self.defs_path, self.GOOD_DEFS)
        self.write(self.strings_path, self.GOOD_STRINGS)
        loc = RavenfallLocalization(self.defs_path, self.strings_path)
        self.assert_good_state(loc)

        broken = {
            "syntax error": self.BAD_YAML,
            "empty file": "",
            "not a mapping": "- a\n- b\n",
            "duplicate key": 'hello: "Hello {name}!"\nhello: "Again"\n',
        }
        for name, text in broken.items():
            with self.subTest(name):
                self.write(self.defs_path, text)
                self.write(self.strings_path, text)
                with self.assertRaises(Exception):
                    loc.load_definitions()
                with self.assertRaises(Exception):
                    loc.load_translations()
                self.assert_good_state(loc)


if __name__ == "__main__":
    unittest.main()
