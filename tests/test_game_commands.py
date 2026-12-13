"""Run with: python -m unittest tests.test_game_commands  (or the full suite)

Table-driven tests for the command translation layer (bot/gamecommands): every
allowed command and alias, every denied command and form, exact-first-word
subcommand matching, argument injection, and the wire content shapes. No
network: ravenpy.search_item is patched the way tests/test_gifting.py does it.
"""

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from ravenpy.enums import ItemTypes

from bot.gamecommands import (
    ALLOWED,
    DENIED,
    UNDECIDED,
    CommandRefused,
    GameCommand,
    TranslateContext,
    minimal_user,
    translate,
)
from bot.gamecommands import parsers
from bot.gamecommands.core import REGISTRY, describe_registry
from bot.message_builders import RavenBotMessageBuilder


def make_item(name, item_type=ItemTypes.TwoHandedSword):
    return SimpleNamespace(id=name.lower(), name=name, type=item_type)


# What fake search_item knows, keyed by the joined query resolve_item builds.
ITEMS = {
    "rune sword": make_item("Rune Sword"),
    "iron ore": make_item("Iron Ore", ItemTypes.Mining),
    "health potion": make_item("Health Potion", ItemTypes.Potion),
    "rope": make_item("Rope", ItemTypes.Crafting),
    "shrimps": make_item("Shrimps", ItemTypes.Food),
    "ferry scroll": make_item("Ferry Scroll", ItemTypes.Scroll),
    "exp multiplier scroll": make_item("Exp Multiplier Scroll", ItemTypes.Scroll),
}


def fake_search(name, limit=10):
    found = ITEMS.get(name.lower())
    return [(found, 100)] if found else []


def ctx(owner=("owner", "stock0"), town=("owner", "stock0", "bob"), find_user=None):
    return TranslateContext(
        owner_characters=set(owner),
        players_in_town=set(town),
        find_user=find_user,
    )


class TranslationTestCase(unittest.TestCase):
    """translate() plus the patched item search, with small helpers."""

    def setUp(self):
        patcher = mock.patch.object(parsers.ravenpy, "search_item", fake_search)
        patcher.start()
        self.addCleanup(patcher.stop)

    def command(self, text, context=None):
        return translate(text, context or ctx())

    def allowed(self, text, identifier, content, context=None):
        command = self.command(text, context)
        self.assertIsInstance(command, GameCommand)
        self.assertEqual(
            (command.identifier, command.content),
            (identifier, content),
            msg=f"{text} translated to {command.identifier} {command.content!r}",
        )

    def refused(self, text, context=None):
        with self.assertRaises(CommandRefused, msg=f"{text} was not refused"):
            self.command(text, context)


class AllowedCommandsTests(TranslationTestCase):
    """Every allowed command with the identifier and content it must produce."""

    ALLOWED = [
        # -- read-only info (RavenBot sends Empty where the game ignores content,
        #    the raw argument where the game parses a string) ------------------
        ("!stats", "player_stats", None),
        ("!stats fishing", "player_stats", "fishing"),
        ("!stats rune sword", "player_stats", "rune sword"),
        ("!skills", "player_stats", None),
        ("!eq", "player_eq", None),
        ("!eq weapon", "player_eq", "weapon"),
        ("!equipment armor", "player_eq", "armor"),
        ("!coins", "player_resources", {}),
        ("!gold", "player_resources", {}),
        ("!res", "player_resources", {}),
        ("!resources", "player_resources", {}),
        ("!resource", "player_resources", {}),
        ("!townres", "town_resources", {}),
        ("!townresources", "town_resources", {}),
        ("!highest", "highest_skill", None),
        ("!highest fishing", "highest_skill", "fishing"),
        ("!top attack", "highest_skill", "attack"),
        ("!hs", "highscore", None),
        ("!highscore fishing", "highscore", "fishing"),
        ("!leaderboard", "highscore", None),
        ("!where", "island_info", {}),
        ("!island", "island_info", {}),
        ("!training", "train_info", {}),
        ("!loot", "get_loot", None),
        ("!loot last raid", "get_loot", "last raid"),
        ("!loot clear", "get_loot", "clear"),
        ("!inspect", "inspect", {}),
        ("!scrolls", "scrolls_count", {}),
        ("!status", "get_status_effects", None),
        ("!effects", "get_status_effects", None),
        ("!online", "player_count", {}),
        ("!multiplier", "multiplier", {}),
        ("!rested", "rested_status", {}),
        ("!version", "client_version", {}),
        ("!villagers", "villagers", {}),
        ("!huts", "villagers", {}),
        ("!dps", "dps", {}),
        ("!damage", "dps", {}),
        ("!dmg", "dps", {}),
        ("!token", "token_count", {}),
        ("!tokens", "token_count", {}),
        ("!count rune sword", "get_item_count", "Rune Sword"),
        ("!items iron ore", "get_item_count", "Iron Ore"),
        ("!usage iron ore", "item_usage", "Iron Ore"),
        ("!uses rope", "item_usage", "Rope"),
        ("!value rune sword", "value_item", "Rune Sword"),
        ("!req rune sword", "req_item", "Rune Sword"),
        ("!requirement rope", "req_item", "Rope"),
        ("!examine", "examine_item", None),
        ("!examine last", "examine_item", "last"),
        ("!examine rune sword", "examine_item", "Rune Sword"),
        ("!weather", "set_weather", ""),
        ("!big", "set_player_scale", 3.0),
        # -- items ---------------------------------------------------------------
        ("!disenchant last", "disenchant", "last"),
        ("!disenchant rune sword", "disenchant", "Rune Sword"),
        ("!enchant rune sword", "enchant", "Rune Sword"),
        ("!enchant cooldown", "enchantment_cooldown", {}),
        ("!enchant cd", "enchantment_cooldown", {}),
        ("!enchant remove cooldown", "clear_enchantment_cooldown", {}),
        ("!enchant remove cd", "clear_enchantment_cooldown", {}),
        ("!enchant clear cooldown", "clear_enchantment_cooldown", {}),
        ("!enchant remove", "disenchant", ""),
        ("!enchant remove rune sword", "disenchant", "Rune Sword"),
        ("!enchant replace rune sword", "enchant", "replace Rune Sword"),
        ("!enchant req rune sword", "enchant", "req Rune Sword"),
        ("!exp", "use_exp_scroll", 1),
        ("!exp 5", "use_exp_scroll", 5),
        ("!use health potion", "use_item", "Health Potion"),
        ("!use ferry scroll", "use_item", "Ferry Scroll"),
        ("!use bottle", "use_item", "bottle"),
        ("!use treasure map", "use_item", "treasure map"),
        ("!use message in a bottle", "use_item", "message in a bottle"),
        ("!use gathering book fishing", "use_item", "gathering book fishing"),
        ("!use large combat book magic 2", "use_item", "large combat book magic 2"),
        ("!use exp scroll", "use_item", "exp scroll"),
        ("!use exp scroll 5", "use_item", "exp scroll 5"),
        ("!use 5 exp scrolls", "use_item", "5 exp scrolls"),
        ("!use exp scroll max", "use_item", "exp scroll max"),
        ("!use exp scrolls 12", "use_item", "exp scrolls 12"),
        ("!consume health potion", "use_item", "Health Potion"),
        ("!eat shrimps", "use_item", "Shrimps"),
        ("!drink health potion", "use_item", "Health Potion"),
        ("!gift owner rune sword 2", "gift_item", "owner Rune Sword 2"),
        ("!gift owner rune sword", "gift_item", "owner Rune Sword 1"),
        ("!gift owner 5 iron ore", "gift_item", "owner Iron Ore 5"),
        ("!gift owner iron ore 5", "gift_item", "owner Iron Ore 5"),
        ("!gift @owner rope", "gift_item", "owner Rope 1"),
        ("!gift stock0 coins 500", "gift_item", "stock0 coins 500"),
        ("!gift owner 500 coins", "gift_item", "owner coins 500"),
        ("!gift owner 500 coin", "gift_item", "owner coins 500"),
        ("!send stock0 iron ore 10", "send_item", "stock0 Iron Ore 10"),
        ("!send 2 rope", "send_item", "2 Rope 1"),
        ("!send 3 iron ore", "send_item", "3 Iron Ore 1"),
        ("!transfer stock0 rope", "send_item", "stock0 Rope 1"),
        # -- crafting and gathering ---------------------------------------------
        ("!craft", "craft", None),
        ("!craft status", "craft", "status"),
        ("!craft cancel", "craft", "cancel"),
        ("!craft rope", "craft", "Rope 1"),
        ("!craft 4 rope", "craft", "Rope 4"),
        ("!craft rope 4", "craft", "Rope 4"),
        ("!brew", "brew", None),
        ("!brew status", "brew", "status"),
        ("!brew abort", "brew", "abort"),
        ("!brew health potion", "brew", "Health Potion 1"),
        ("!conjure 5 health potion", "brew", "Health Potion 5"),
        ("!alchemise health potion", "brew", "Health Potion 1"),
        ("!alchemize health potion", "brew", "Health Potion 1"),
        ("!cook", "cook", None),
        ("!cook status", "cook", "status"),
        ("!cook shrimps", "cook", "Shrimps 1"),
        ("!cook 10 shrimps", "cook", "Shrimps 10"),
        ("!prepare shrimps", "cook", "Shrimps 1"),
        ("!gather", "gather", None),
        ("!gather mushroom", "gather", "mushroom"),
        ("!mine", "mine", None),
        ("!mine iron ore", "mine", "iron ore"),
        ("!farm potato", "farm", "potato"),
        ("!chop willow", "chop", "willow"),
        ("!fish shrimp", "fish", "shrimp"),
        # -- combat and events ---------------------------------------------------
        ("!dungeon", "dungeon_join", None),
        ("!dungeon skill", "dungeon_skill_get", {}),
        ("!dungeon skill magic", "dungeon_skill", "magic"),
        ("!dungeon style attack", "dungeon_skill", "attack"),
        ("!dungeon skill reset", "dungeon_skill_clear", {}),
        ("!dungeon skill clear", "dungeon_skill_clear", {}),
        ("!dungeon skill atk", "dungeon_skill", "atk"),
        ("!raid", "raid_join", None),
        ("!raid skill", "raid_skill_get", {}),
        ("!raid skill ranged", "raid_skill", "ranged"),
        ("!raid style all", "raid_skill", "all"),
        ("!raid skill clear", "raid_skill_clear", {}),
        ("!arena", "arena_join", {}),
        ("!arena join", "arena_join", {}),
        ("!arena leave", "arena_leave", {}),
        ("!duel accept", "duel_accept", {}),
        ("!duel decline", "duel_decline", {}),
        ("!duel cancel", "duel_cancel", {}),
        # -- tavern games ---------------------------------------------------------
        ("!tictactoe", "ttt_activate", {}),
        ("!ttt", "ttt_activate", {}),
        ("!ttt reset", "ttt_reset", {}),
        ("!tictactoe 4", "ttt_play", 4),
        ("!race", "pet_race_play", {}),
        ("!racing", "pet_race_play", {}),
        ("!race reset", "pet_race_reset", {}),
        # -- quests ----------------------------------------------------------------
        ("!quest", "quest_command", ""),
        ("!quests", "quest_command", ""),
        ("!quest accept 2", "quest_command", "accept 2"),
        ("!quest take weekly", "quest_command", "take weekly"),
        ("!quest deliver", "quest_command", "deliver"),
        ("!quest chains 2", "quest_command", "chains 2"),
        ("!quest begin shipwright", "quest_command", "begin shipwright"),
        ("!quest stream", "quest_command", "stream"),
        ("!quest village", "quest_command", "village"),
        ("!quest give", "quest_command", "give"),
        ("!quest vote 2", "quest_command", "vote 2"),
        ("!quest list", "quest_command", "list"),
        ("!quest abandon chain", "quest_command", "abandon chain"),
        ("!title", "quest_command", "title"),
        ("!titles", "quest_command", "title"),
        ("!achievements", "quest_command", "achievements"),
        ("!achievement", "quest_command", "achievements"),
        ("!hero", "quest_command", "hero"),
        ("!hero join", "quest_command", "hero join"),
        ("!hero fight", "quest_command", "hero fight"),
        ("!hero heal", "quest_command", "hero heal"),
        ("!hero taunt", "quest_command", "hero taunt"),
        ("!hero cheer", "quest_command", "hero cheer"),
        ("!hero revive", "quest_command", "hero revive"),
        ("!hero res", "quest_command", "hero res"),
        ("!hero up", "quest_command", "hero up"),
        ("!hero 2", "quest_command", "hero 2"),
        ("!hero elite", "quest_command", "hero elite"),
        ("!ravebridge", "quest_command", "ravebridge"),
        ("!ravebridge join", "quest_command", "ravebridge join"),
        ("!ravebridge leave", "quest_command", "ravebridge leave"),
        ("!ravebridge back", "quest_command", "ravebridge back"),
        ("!ravebridge follow", "quest_command", "ravebridge follow"),
        ("!ravebridge fight", "quest_command", "ravebridge fight"),
        ("!ravebridge heal", "quest_command", "ravebridge heal"),
        ("!ravebridge revive", "quest_command", "ravebridge revive"),
        ("!ravebridge status", "quest_command", "ravebridge status"),
        ("!ravebridge info", "quest_command", "ravebridge info"),
        ("!ravebridge end", "quest_command", "ravebridge end"),
        ("!rb revive", "quest_command", "ravebridge revive"),
        ("!shop", "shop_command", ""),
        ("!shelves", "shop_command", ""),
        ("!shop list", "shop_command", "list"),
        # -- the tower: a deliberate pass-through the game parses ------------------
        ("!tower", "tower_command", ""),
        ("!tower leave", "tower_command", "leave"),
        ("!tower boss", "tower_command", "boss"),
        ("!tower boss now", "tower_command", "boss now"),
        ("!tower climb", "tower_command", "climb"),
        ("!tower part 3", "tower_command", "part 3"),
        ("!tower floor 2", "tower_command", "floor 2"),
        ("!tower 1-3", "tower_command", "1-3"),
        ("!tower town", "tower_command", "town"),
        ("!tower rest", "tower_command", "rest"),
        ("!tower talk elm", "tower_command", "talk elm"),
        ("!tower map", "tower_command", "map"),
        ("!tower info", "tower_command", "info"),
        ("!tower records 1-10", "tower_command", "records 1-10"),
        ("!tower scroll", "tower_command", "scroll"),
        ("!tower vote climb", "tower_command", "vote climb"),
        ("!tower rush info", "tower_command", "rush info"),
        ("!tower wait", "tower_command", "wait"),
        # -- decor and boats --------------------------------------------------------
        ("!decor", "decor_command", ""),
        ("!decor price fountain", "decor_command", "price fountain"),
        ("!decor gift snowman", "decor_command", "gift snowman"),
        ("!decor give fountain", "decor_command", "give fountain"),
        ("!boat", "boat_command", ""),
        ("!boat list", "boat_command", "list"),
        ("!boat invite bob", "boat_command", "invite bob"),
        ("!boat join bob", "boat_command", "join bob"),
        ("!boat accept", "boat_command", "accept"),
        ("!boat decline", "boat_command", "decline"),
        ("!boat leave", "boat_command", "leave"),
        ("!boat build fishing boat", "boat_command", "build fishing boat"),
        ("!boat buy galleon", "boat_command", "buy galleon"),
        ("!boat looks", "boat_command", "looks"),
        ("!boat hull 3", "boat_command", "hull 3"),
        ("!boat sails clan", "boat_command", "sails clan"),
        # -- gear and looks ----------------------------------------------------------
        ("!equip all", "equip", "all"),
        ("!unequip all", "unequip", "all"),
        ("!unequip ALL", "unequip", "all"),
        ("!unequip rune sword", "unequip", "rune sword"),
        ("!toggle helmet", "toggle_helmet", {}),
        ("!toggle helm", "toggle_helmet", {}),
        ("!toggle Cape", "toggle_cape", {}),
        ("!toggle cloak", "toggle_cape", {}),
        ("!toggle pet", "toggle_pet", {}),
        ("!diaper", "toggle_diaper_mode", {}),
        ("!diaper on", "toggle_diaper_mode", {}),
        ("!equip Tank", "equip", "tank"),
        ("!equip RUNE sword", "equip", "rune sword"),
        ("!outfit", "outfit_command", ""),
        ("!outfit save", "outfit_command", "save"),
        ("!outfit auto off", "outfit_command", "auto off"),
        ("!outfits mining", "outfit_command", "mining"),
        ("!skin", "skin_command", ""),
        ("!skin off chest", "skin_command", "off chest"),
        ("!skins santa coat", "skin_command", "santa coat"),
        ("!equip daggers", "equip", "daggers"),
        ("!pet", "get_pet", None),
        ("!pet Blue Orb", "set_pet", "blue orb"),
        ("!claim 2", "redeem_tokens", "2"),
        ("!redeem 2 5", "redeem_tokens", "2 5"),
        ("!title 2", "quest_command", "title 2"),
        ("!title off", "quest_command", "title off"),
        ("!titles 1", "quest_command", "title 1"),
        ("!loadout 1 cleave", "skills_command", "loadout 1 cleave"),
        ("!loadout clear 3", "skills_command", "loadout clear 3"),
        ("!ravebridge stop", "quest_command", "ravebridge stop"),
        ("!quest rb stop", "quest_command", "ravebridge stop"),
        # -- skill trees, gems, pets --------------------------------------------------
        ("!tree", "skills_command", ""),
        ("!tree Might", "skills_command", "Might"),
        ("!skilltree gathering", "skills_command", "gathering"),
        ("!talents cleave", "skills_command", "cleave"),
        ("!learn cleave", "skills_command", "learn cleave"),
        ("!learn brute force", "skills_command", "learn brute force"),
        ("!respec", "skills_command", "respec"),
        ("!respec confirm", "skills_command", "respec confirm"),
        ("!loadout", "skills_command", "loadout"),
        ("!gems", "gems_command", ""),
        ("!gem", "gems_command", ""),
        ("!gems enchant ruby 5", "gems_command", "enchant ruby 5"),
        ("!gems combine ruby flawed", "gems_command", "combine ruby flawed"),
        ("!gems diamond", "gems_command", "diamond"),
        ("!socket rune sword ruby", "gems_command", "socket rune sword ruby"),
        ("!socket rune sword flawless ruby 2", "gems_command", "socket rune sword flawless ruby 2"),
        ("!socket", "gems_command", "socket"),
        ("!unsocket rune sword", "gems_command", "unsocket rune sword"),
        ("!unsocket rune sword 2", "gems_command", "unsocket rune sword 2"),
        ("!pets", "pet_command", ""),
        ("!battlepet", "pet_command", ""),
        ("!pets stable", "pet_command", "stable"),
        ("!pets use Bun", "pet_command", "use Bun"),
        ("!pets slot 2 howl", "pet_command", "slot 2 howl"),
        ("!pets release Bun", "pet_command", "release Bun"),
        ("!pets evolve", "pet_command", "evolve"),
        ("!tame", "tame_command", ""),
        ("!tame bunny", "tame_command", "bunny"),
        ("!tame red dragon", "tame_command", "red dragon"),
        ("!tame stop", "tame_command", "stop"),
        # -- the banana island ----------------------------------------------------------
        ("!dig", "mangrove_command", "dig"),
        ("!banana", "mangrove_command", "banana"),
        ("!bananas", "mangrove_command", "banana"),
        ("!banana feed", "mangrove_command", "banana feed"),
        ("!banana feed 20", "mangrove_command", "banana feed 20"),
        ("!banana golden", "mangrove_command", "banana golden"),
        ("!regatta", "mangrove_command", "regatta"),
        ("!regatta leave", "mangrove_command", "regatta leave"),
        ("!regatta start", "mangrove_command", "regatta start"),
        ("!regatta wind bob", "mangrove_command", "regatta wind bob"),
        ("!regatta keg", "mangrove_command", "regatta keg"),
        ("!regatta kraken", "mangrove_command", "regatta kraken"),
        ("!regatta swim", "mangrove_command", "regatta swim"),
        # -- movement --------------------------------------------------------------------
        ("!sail", "ferry_enter", {}),
        ("!sail kyo", "ferry_travel", "kyo"),
        ("!sail mangrove", "ferry_travel", "mangrove"),
        ("!sail tower", "ferry_travel", "tower"),
        ("!sail stop", "ferry_leave", {}),
        ("!disembark", "ferry_leave", {}),
        ("!disembark now", "ferry_leave", {}),
        ("!travel ironhill", "ferry_travel", "ironhill"),
        ("!ferry", "ferry_info", {}),
        ("!ferry info", "ferry_info", {}),
        ("!ferry boost", "ferry_boost", {}),
        ("!onsen", "onsen_join", {}),
        ("!rest", "onsen_join", {}),
        ("!onsen leave", "onsen_leave", {}),
        ("!rest leave", "onsen_leave", {}),
        ("!teleport kyo", "teleport_island", "kyo"),
    ]

    def test_allowed_commands(self):
        for text, identifier, content in self.ALLOWED:
            with self.subTest(text):
                self.allowed(text, identifier, content)


class TrainTests(TranslationTestCase):
    """!train/!task, reproduced from TrainCommandProcessor.cs."""

    TRAIN = [
        ("!train fishing", "task", {"Task": "Fishing", "Arguments": ["fishing"]}),
        ("!task fishing", "task", {"Task": "Fishing", "Arguments": ["fishing"]}),
        ("!train fishing 90", "task", {"Task": "Fishing", "Arguments": ["fishing", "90"]}),
        ("!train 90 fishing", "task", {"Task": "Fishing", "Arguments": ["fishing", "90"]}),
        ("!train wood", "task", {"Task": "Woodcutting", "Arguments": ["wood"]}),
        ("!train woodcutting 500", "task", {"Task": "Woodcutting", "Arguments": ["woodcutting", "500"]}),
        ("!train wdc", "task", {"Task": "Woodcutting", "Arguments": ["wdc"]}),
        ("!train chomp", "task", {"Task": "Woodcutting", "Arguments": ["chomp"]}),
        ("!train fsh", "task", {"Task": "Fishing", "Arguments": ["fsh"]}),
        ("!train cooking", "task", {"Task": "Cooking", "Arguments": ["cooking"]}),
        ("!train ckn", "task", {"Task": "Cooking", "Arguments": ["ckn"]}),
        ("!train craft", "task", {"Task": "Crafting", "Arguments": ["craft"]}),
        ("!train mining", "task", {"Task": "Mining", "Arguments": ["mining"]}),
        ("!train min", "task", {"Task": "Mining", "Arguments": ["min"]}),
        ("!train farm", "task", {"Task": "Farming", "Arguments": ["farm"]}),
        ("!train fm", "task", {"Task": "Farming", "Arguments": ["fm"]}),
        ("!train gath", "task", {"Task": "Gathering", "Arguments": ["gath"]}),
        ("!train alch", "task", {"Task": "Brewing", "Arguments": ["alch"]}),
        ("!train brew 200", "task", {"Task": "Brewing", "Arguments": ["brew", "200"]}),
        ("!train atk", "task", {"Task": "Fighting", "Arguments": ["atk"]}),
        ("!train attack", "task", {"Task": "Fighting", "Arguments": ["attack"]}),
        ("!train att", "task", {"Task": "Fighting", "Arguments": ["att"]}),
        ("!train def", "task", {"Task": "Fighting", "Arguments": ["def"]}),
        ("!train str 99", "task", {"Task": "Fighting", "Arguments": ["str", "99"]}),
        ("!train all", "task", {"Task": "Fighting", "Arguments": ["all"]}),
        ("!train magic", "task", {"Task": "Fighting", "Arguments": ["magic"]}),
        ("!train ranged", "task", {"Task": "Fighting", "Arguments": ["ranged"]}),
        ("!train heal", "task", {"Task": "Fighting", "Arguments": ["heal"]}),
        ("!train healing", "task", {"Task": "Fighting", "Arguments": ["healing"]}),
        # WhereNot in TrainCommandProcessor.cs drops every copy of the level word.
        ("!train fishing 90 90", "task", {"Task": "Fishing", "Arguments": ["fishing", "90"]}),
        ("!train SAILING", "ferry_enter", {}),
        ("!train sail 50", "ferry_enter", {}),
    ]

    REFUSED = [
        "!train",                       # RavenBot answers a help text and sends nothing
        "!train slayer",                # chat reply only: slayer trains in raids and dungeons
        "!train slay 50",
        "!train xyzzy",                 # not a skill
        "!train 50",                    # a level without a skill
        "!train fishing 1000",          # level above the game's top level
        "!train fishing 0",
        "!train fishing -5",
    ]

    def test_train_forms(self):
        for text, identifier, content in self.TRAIN:
            with self.subTest(text):
                self.allowed(text, identifier, content)

    def test_train_refused(self):
        for text in self.REFUSED:
            with self.subTest(text):
                self.refused(text)

    def test_level_is_pulled_from_anywhere_and_dropped(self):
        # TrainCommandProcessor.cs removes the number wherever it stands and
        # sends only the skill and the level.
        self.allowed(
            "!train 90 fishing",
            "task",
            {"Task": "Fishing", "Arguments": ["fishing", "90"]},
        )


class DeniedCommandsTests(TranslationTestCase):
    """Denied commands, denied forms, and forms that would send nothing."""

    DENIED = [
        # whole commands the streamer has said no to
        "!join", "!join 2", "!leave", "!leave ferry", "!clan", "!clan info", "!clan join",
        "!auto", "!auto dungeon", "!auto raid 5", "!auto rest", "!auto limit 50k",
        "!village", "!village res", "!town", "!town melee", "!raidwar", "!raidwar zerratar",
        "!pirates", "!pirate", "!rpg", "!rpg join", "!rpg task fishing", "!rpg update",
        "!ravenfall", "!ravenfall reload", "!ravenfall update", "!ravenfall help",
        "!sell", "!sell 10 rune sword 55k", "!buy", "!buy rune 2h sword 1 150k",
        "!vendor", "!vendor 10 iron ore", "!market", "!market buy rune 2h sword 55k",
        "!kick", "!kick zerratar", "!kick afk",
        "!unstuck", "!unstuck all", "!unstuck bob", "!stuck", "!stuck training",
        "!monster", "!monster zerratar", "!day", "!night",
        "!explimit", "!explimit 50", "!noitemreq",
        "!upload", "!upload log", "!help", "!pubsub", "!channelpointrewards",
        "!drop", "!drop random", "!add", "!add bob",
        "!appearance", "!appearance tall", "!appearance 1,2,3",
        # forms of allowed commands that the game would only answer with usage
        "!unequip", "!unequip xyzzy", "!toggle", "!toggle hat", "!toggle helmet cape",
        "!toggle helmetx", "!toggle mypet",
        # mixed commands: the denied forms
        "!small zerratar",
        "!big zerratar", "!big bob",
        "!show bob", "!show home",
        "!inspect bob alice",
        "!arena start", "!arena begin", "!arena end", "!arena cancel",
        "!arena kick bob", "!arena add bob", "!arena startx",
        "!dungeon start", "!dungeon force", "!dungeon stop", "!dungeon stopnow",
        "!dungeon proceed", "!dungeon next room", "!dungeon kill boss", "!dungeon kill",
        "!dungeon join", "!dungeon join on", "!dungeon auto", "!dungeon auto 5",
        "!raid start", "!raid force", "!raid stop", "!raid kill boss", "!raid join", "!raid join on",
        "!raid auto", "!raid auto 5",
        "!raid zerratar", "!raid xyzzy",
        "!weather storm", "!weather clear", "!weather rain",
        "!hero start", "!hero end", "!hero stop",
        "!ravebridge start", "!ravebridge open",
        "!tower close", "!tower all", "!tower all part 3", "!tower everyone", "!tower group",
        "!tower auto", "!tower auto on", "!tower autojoin on", "!tower vote autojoin", "!tower quit", "!tower end", "!tower stop",
        "!tower rush", "!tower rush 4", "!tower rush 3-1 4-10", "!tower rush all", "!tower rush stop",
        "!tower rush skip", "!tower vote rush", "!tower bossrush", "!tower rush info 4",
        "!shop remove 3", "!shop price 3 2500", "!shop report",
        # forms that would only draw an error or usage reply, or send nothing at all
        "!equip", "!equip xyzzy", "!claim", "!redeem",
        "!enchant", "!use", "!disenchant", "!value", "!req", "!count", "!items",
        "!usage", "!teleport", "!travel", "!duel", "!gift owner", "!send owner",
        "!craft 4", "!brew 5",
        # unknown commands
        "!xyzzy", "!!dungeon", "", "   ",
    ]

    def test_denied(self):
        for text in self.DENIED:
            with self.subTest(text):
                self.refused(text)

    def test_denied_message_distinguishes_unknown_from_not_allowed(self):
        with self.assertRaises(CommandRefused) as caught:
            self.command("!join")
        self.assertEqual(str(caught.exception), "!join is not allowed")
        with self.assertRaises(CommandRefused) as caught:
            self.command("!xyzzy")
        self.assertEqual(str(caught.exception), "!xyzzy is not a Ravenfall command")


class ExactFirstWordTests(TranslationTestCase):
    """Subcommands match the exact first word; RavenBot's substring matching is
    deliberately not copied ("!dungeon xyz stop" must NOT stop the dungeon)."""

    SUBSTRING_TRAPS = [
        "!dungeon xyz stop",       # RavenBot's Contains("stop") would stop it
        "!dungeon stopx",          # ...and Contains("start")/Contains("stop") half-match
        "!dungeon startx",
        "!dungeon joinx on",
        "!raid xyz stop",
        "!raid kill bossy",
        "!ferry boosts",           # RavenBot's StartsWith("boost") would use a scroll
        "!onsen leaving",          # RavenBot's Contains("leave") would leave
        "!arena kickoff bob",
    ]

    UNKNOWN_FORMS = [
        "!dungeon xyzzy",
        "!raid xyzzy",
        "!arena xyzzy",
        "!hero xyzzy",
        "!ravebridge xyzzy",
        "!shop xyzzy",
        "!boat xyzzy",
        "!ferry xyzzy",
        "!onsen xyzzy",
        "!race xyzzy",
        "!ttt xyzzy",
        "!decor xyzzy snowman",
        "!ttt 10",                 # squares are 1-9
        "!ttt 4 5",
        "!dungeon style",          # alone: RavenBot sends nothing (only "skill" alone matches)
        "!sail kyo bob",           # the two-word form targets a player for mods only
        "!travel home away",
        "!teleport kyo now",
        "!teleport tower",         # no teleportation tome exists for the tower
        "!sail zerratar",
        "!dungeon skill xyzzy",
        "!raid skill xyzzy",
    ]

    def test_substring_traps_are_refused(self):
        for text in self.SUBSTRING_TRAPS:
            with self.subTest(text):
                self.refused(text)

    def test_unknown_forms_are_refused(self):
        for text in self.UNKNOWN_FORMS:
            with self.subTest(text):
                self.refused(text)

    # The game routes these on to other commands (QuestChat.HandleAsync, TowerCommand.cs),
    # so they must not get around those commands' denied forms.
    ROUTED_BYPASSES = [
        "!quest ravebridge start",
        "!quest RB start",
        "!quest hero start",
        "!quest hero end",
        "!tower vote all",
        "!tower vote auto",
        "!tower vote close",
    ]

    def test_routed_forms_follow_the_target_commands_rules(self):
        for text in self.ROUTED_BYPASSES:
            with self.subTest(text):
                self.refused(text)
        self.allowed("!quest ravebridge end", "quest_command", "ravebridge end")
        self.allowed("!quest hero heal", "quest_command", "hero heal")
        self.allowed("!quest title", "quest_command", "title")
        self.allowed("!quest ach", "quest_command", "achievements")
        self.allowed("!tower vote climb", "tower_command", "vote climb")

    def test_known_first_words_still_work(self):
        self.allowed("!dungeon skill healing", "dungeon_skill", "healing")
        self.allowed("!onsen leave", "onsen_leave", {})
        self.allowed("!ferry boost", "ferry_boost", {})
        self.allowed("!ttt 9", "ttt_play", 9)


class GiftAndSendTests(TranslationTestCase):
    """!gift and !send: owner-only recipients, canonical items, capped counts."""

    def test_gift_to_a_non_owner_character_is_refused(self):
        self.refused("!gift bob coins 100")
        self.refused("!gift bob rune sword 2")
        self.refused("!gift zerratar coins 999")

    def test_send_to_a_non_owner_character_is_refused(self):
        self.refused("!send bob iron ore 5")
        self.refused("!send 9 rope")

    def test_send_accepts_character_numbers_and_owner_names(self):
        self.allowed("!send 1 rope", "send_item", "1 Rope 1")
        self.allowed("!send stock0 rope 3", "send_item", "stock0 Rope 3")

    def test_argument_injection_is_refused(self):
        # The task's example: an extra word after the coins.
        self.refused("!gift bob coins 999 extra")       # also a non-owner
        self.refused("!gift owner coins 999 extra")     # the extra word smuggles nothing
        self.refused("!gift owner coins extra 999")
        self.refused("!gift owner rune sword 2 2")       # two counts
        # names with symbols or spaces
        self.refused("!gift own er rune sword")
        self.refused("!gift <script> rune sword")
        self.refused("!gift owner!! rune sword")
        self.refused("!duel not a name")
        self.refused("!duel <script>")

    def test_item_sets_are_refused(self):
        self.refused("!gift owner rune set")
        self.refused("!gift owner rune set 5")
        self.refused("!gift owner abraxas armor set 5")
        self.refused("!send owner rune set")

    def test_counts_are_capped(self):
        self.refused("!gift owner coins 99999999999999")
        self.refused("!gift owner rune sword 999999999")
        self.refused("!send stock0 rope 999999999")
        self.refused("!gift owner coins 0")
        self.refused("!gift owner coins -5")
        self.refused("!craft 999999999999 rope")
        self.refused("!brew 999999999999 health potion")

    def test_unresolved_items_are_refused(self):
        self.refused("!gift owner sword of doom")
        self.refused("!count sword of doom")
        self.refused("!value sword of doom")

    def test_a_low_search_score_is_refused(self):
        # bot/gifting.py's threshold: score >= 85, or no item.
        weak = make_item("Rune Sword")
        with mock.patch.object(parsers.ravenpy, "search_item", return_value=[(weak, 60)]):
            self.refused("!count rune sword")

    def test_coins_accept_either_order_and_the_singular(self):
        self.allowed("!gift owner coins 500", "gift_item", "owner coins 500")
        self.allowed("!gift owner 500 coins", "gift_item", "owner coins 500")
        self.allowed("!gift owner coin 500", "gift_item", "owner coins 500")


class UseAndExpTests(TranslationTestCase):
    """!use's special forms and the !exp scroll choice."""

    def test_use_raid_and_dungeon_scrolls_are_refused(self):
        # The game would start the event (UseItem.cs redirects to
        # RaidForce/DungeonForce), which the policy denies.
        self.refused("!use raid scroll")
        self.refused("!use dungeon scroll")
        self.refused("!use 5 raid scrolls")

    def test_use_counts_only_work_for_scrolls_and_books(self):
        self.refused("!use health potion 5")
        self.refused("!use ferry scroll 2")
        self.allowed("!use exp scroll 5", "use_item", "exp scroll 5")

    def test_use_book_queries_are_word_checked(self):
        self.allowed("!use book fishing", "use_item", "book fishing")
        self.allowed("!use small gathering book", "use_item", "small gathering book")
        self.refused("!use book of doom spells")
        self.refused("!use gathering book fishing 999999")

    def test_use_snowball_names_one_player(self):
        # v0.9.8.3a: UseItem.cs hands "snowball <name>" to SnowballFight.
        self.allowed("!use snowball bob", "use_item", "snowball bob")
        self.allowed("!use Snowballs @bob", "use_item", "snowball bob")
        self.refused("!use snowball")
        self.refused("!use snowball bob alice")
        self.refused("!use snowball b;ob")

    def test_snowball_is_use_snowball(self):
        # ROBot's !snowball <name> sends !use snowball <name>.
        self.allowed("!snowball bob", "use_item", "snowball bob")
        self.allowed("!snowball @Bob", "use_item", "snowball Bob")
        self.refused("!snowball")
        self.refused("!snowball bob alice")

    def test_exp_takes_one_capped_number(self):
        self.allowed("!exp", "use_exp_scroll", 1)
        self.allowed("!exp 5", "use_exp_scroll", 5)
        self.allowed("!exp 100", "use_exp_scroll", 100)
        self.refused("!exp 0")
        self.refused("!exp -3")
        self.refused("!exp 101")
        self.refused("!exp 5 5")
        self.refused("!exp five")

    def test_exp_means_use_exp_scroll_not_the_multiplier(self):
        # RavenBot registers !exp twice; the live one is ExpMultiplierProcessor
        # (exp_multiplier). The policy deliberately picks the scroll one.
        command = self.command("!exp 5")
        self.assertEqual(command.identifier, "use_exp_scroll")
        self.assertEqual(command.content, 5)


class DuelTests(TranslationTestCase):
    """!duel targets: name validation, the town gate, and the User lookup."""

    def test_duel_bare_is_refused(self):
        self.refused("!duel")

    def test_duel_target_builds_a_minimal_user(self):
        command = self.command("!duel bob")
        self.assertEqual(command.identifier, "duel")
        self.assertEqual(command.content, minimal_user("bob"))
        self.assertEqual(command.content["Username"], "bob")
        self.assertEqual(command.content["Id"], "00000000-0000-0000-0000-000000000000")

    def test_duel_target_with_a_leading_at(self):
        command = self.command("!duel @bob")
        self.assertEqual(command.content, minimal_user("bob"))

    def test_duel_target_must_be_in_town_when_the_town_is_known(self):
        self.refused("!duel zerratar")
        allowed_anyway = ctx(town=())
        self.allowed("!duel zerratar", "duel", minimal_user("zerratar"), context=allowed_anyway)

    def test_duel_target_uses_the_injected_lookup(self):
        user = {"Id": "abc", "Username": "bob", "PlatformId": "42", "Platform": "twitch"}
        context = ctx(find_user=lambda name: user if name.lower() == "bob" else None)
        self.allowed("!duel bob", "duel", user, context=context)

    def test_duel_accept_is_exact(self):
        self.allowed("!duel accept", "duel_accept", {})
        self.refused("!duel accept now")


class CommandWordTests(TranslationTestCase):
    """The command word itself: aliases, case, the optional !, whitespace."""

    def test_command_word_is_case_insensitive_and_prefix_optional(self):
        self.allowed("!TRAIN fishing", "task", {"Task": "Fishing", "Arguments": ["fishing"]})
        self.allowed("train fishing", "task", {"Task": "Fishing", "Arguments": ["fishing"]})
        self.allowed("!Dungeon", "dungeon_join", None)
        self.allowed("!FERRY BOOST", "ferry_boost", {})

    def test_extra_whitespace_is_normalized(self):
        self.allowed("!quest   accept   2", "quest_command", "accept 2")
        self.allowed("  !stats   fishing  ", "player_stats", "fishing")


class PassThroughWordTests(TranslationTestCase):
    """Pass-through commands only accept plain short words, so nothing can be
    smuggled past the game's own parsers."""

    REFUSED = [
        "!stats fishing;drop table",
        "!quest accept 2;restart",
        "!quest " + "word " * 9,
        "!tower boss now please!!!",
        "!tame bunny; unstuck",
        "!learn cleave, drop all",
        "!gems rub\x00y",
        "!quest\u200baccept 2",
        "!quest accept\u200b2",
        "!pets use " + "B" * 40,
        "!tree Might<script>",
    ]

    def test_smuggling_is_refused(self):
        for text in self.REFUSED:
            with self.subTest(text):
                self.refused(text)

    def test_plain_words_still_pass_through(self):
        self.allowed("!quest accept 2", "quest_command", "accept 2")
        self.allowed("!tree Might", "skills_command", "Might")
        self.allowed("!tame red dragon", "tame_command", "red dragon")


class ContentShapeTests(TranslationTestCase):
    """The content matches what the game's handler for the identifier parses
    (RavenfallApi.cs sends Empty as {}, a missing string as null)."""

    def test_empty_content_serializes_like_ravenbot_empty(self):
        command = self.command("!coins")
        self.assertEqual(json.dumps(command.content), "{}")

    def test_a_missing_string_argument_serializes_to_null(self):
        command = self.command("!dungeon")
        self.assertEqual(json.dumps(command.content), "null")
        command = self.command("!stats")
        self.assertEqual(json.dumps(command.content), "null")

    def test_string_arguments_are_json_strings(self):
        command = self.command("!gift owner rope", ctx())
        self.assertEqual(json.dumps(command.content), '"owner Rope 1"')
        command = self.command("!weather")
        self.assertEqual(json.dumps(command.content), '""')

    def test_numbers_are_json_numbers(self):
        self.assertEqual(json.dumps(self.command("!ttt 4").content), "4")
        self.assertEqual(json.dumps(self.command("!exp 5").content), "5")
        self.assertEqual(json.dumps(self.command("!big").content), "3.0")

    def test_task_content_uses_the_csharp_property_names(self):
        command = self.command("!train fishing 90")
        self.assertEqual(json.loads(json.dumps(command.content)), {
            "Task": "Fishing",
            "Arguments": ["fishing", "90"],
        })

    def test_a_game_command_fits_the_message_builder(self):
        # The !control cog wraps the command in RavenBotMessageBuilder; its
        # Content is exactly json.dumps(content).
        command = self.command("!gift owner rope 2")
        built = RavenBotMessageBuilder(
            sender={"Username": "owner"},
            identifier=command.identifier,
            content=command.content,
        ).build_dict()
        self.assertEqual(built["Identifier"], "gift_item")
        self.assertEqual(built["Content"], '"owner Rope 2"')


class RegistryTests(unittest.TestCase):
    """The allowlist table itself: complete against RavenBot's registration
    list, unique, and consistent between states and handlers."""

    # Every alias LocalBot.Shared/DefaultTextCommandHandler.cs registers,
    # including the debug-only !drop and !add.
    EXPECTED_ALIASES = {
        "drop", "add", "ravenfall", "appearance", "stats", "skills", "eq",
        "equipment", "coins", "gold", "res", "resources", "resource", "townres",
        "townresources", "highest", "top", "leaderboard", "highscore", "hs",
        "dungeon", "auto", "clan", "duel", "kick", "arena", "craft", "brew",
        "conjure", "alchemise", "alchemize", "cook", "prepare", "gather",
        "mine", "farm", "chop", "fish", "join", "unstuck", "stuck", "leave",
        "where", "island", "training", "loot", "vendor", "disenchant", "gift",
        "value", "req", "requirement", "toggle", "rpg", "show", "send",
        "transfer", "monster", "small", "big", "day", "night", "weather",
        "travel", "online", "pet", "multiplier", "unequip", "equip", "enchant",
        "raid", "raidwar", "diaper", "inspect", "scrolls", "exp", "examine",
        "status", "effects", "use", "consume", "eat", "drink", "teleport",
        "noitemreq", "explimit", "claim", "redeem", "token", "tokens", "sell",
        "buy", "train", "task", "sail", "disembark", "ferry", "market", "help",
        "onsen", "rest", "rested", "version", "count", "items", "usage",
        "uses", "village", "town", "villagers", "huts", "pubsub",
        "channelpointrewards", "dps", "damage", "dmg", "upload", "tictactoe",
        "ttt", "race", "racing", "quest", "quests", "title", "titles",
        "achievements", "achievement", "ravebridge", "rb", "hero", "shop",
        "shelves", "decor", "boat", "tree", "skilltree", "talents", "learn",
        "loadout", "respec", "gems", "gem", "socket", "unsocket", "pets",
        "battlepet", "tame", "outfit", "outfits", "skin", "skins", "tower", "dig", "banana",
        "bananas", "regatta", "pirates", "pirate",
        # ROBot only (ROBot.Core/Chat/Commands/Snowball.cs)
        "snowball",
    }

    def test_every_ravenbot_alias_has_an_entry(self):
        self.assertEqual(set(REGISTRY), self.EXPECTED_ALIASES)

    def test_every_entry_state_is_known(self):
        for alias, spec in REGISTRY.items():
            self.assertIn(spec.state, (ALLOWED, DENIED, UNDECIDED), msg=alias)

    def test_allowed_commands_have_handlers_and_denied_do_not(self):
        for alias, spec in REGISTRY.items():
            if spec.state == ALLOWED:
                self.assertIsNotNone(spec.handler, msg=alias)
            elif spec.handler is not None:
                # A refused command may only carry a handler to split its forms
                # (show, small); none of those forms may be allowed.
                self.assertIsNotNone(spec.forms, msg=alias)
                self.assertNotIn(ALLOWED, spec.forms.values(), msg=alias)

    def test_describe_registry_lists_every_alias(self):
        rows = describe_registry()
        self.assertEqual(len(rows), len(REGISTRY))
        self.assertEqual({row[0] for row in rows}, set(REGISTRY))

    def test_undecided_entries_are_grouped_for_flipping(self):
        undecided = {alias for alias, spec in REGISTRY.items() if spec.state == UNDECIDED}
        self.assertEqual(undecided, set())


class InspectShowSmallTests(TranslationTestCase):
    """!inspect sends a named target as that player; bare !show and !small are allowed."""

    def test_inspect_target_is_sent_as_that_player(self):
        command = self.command("!inspect Bob")
        self.assertEqual((command.identifier, command.content, command.sender_name), ("inspect", {}, "Bob"))
        self.assertIsNone(self.command("!inspect").sender_name)

    def test_bare_show_and_small_are_allowed(self):
        self.assertEqual(self.command("!show").identifier, "observe")
        self.assertEqual(self.command("!small").identifier, "set_player_scale")


if __name__ == "__main__":
    unittest.main()
