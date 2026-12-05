from typing import Iterable, List, Dict, NamedTuple, Optional, Pattern
from enum import Enum
import re
import os
import struct
import logging
from ruamel.yaml import YAML
from ruamel import yaml as yamllib
from dataclasses import dataclass, field
import random

# Configure logging
logger = logging.getLogger(__name__)

# Compiled regex patterns for string matching and translation
MATCH_DEF_TOKENIZER: Pattern = re.compile(r"{(?P<given>[a-zA-Z_0-9]+)}|{{(?P<parsed>[a-zA-Z_0-9]+(:((?:(?!}})).)+)?)}}|(?P<nothing>[^{}]*)")
TRANSLATE_TOKENIZER: Pattern = re.compile(r'{(?P<given>[a-zA-Z_0-9]+)}|{{(?P<eval>((?:(?!}})).)+)}}|(?P<nothing>[^{}]*)')
FSTRINGS: Pattern = re.compile(r'{([a-zA-Z_0-9]+)}')
SKILL_BONUS: Pattern = re.compile(r'\[\+(\d+\.\d+)\]')

class StringArgType(Enum):
    GIVEN = 0
    PARSED = 1

class StringArg(NamedTuple):
    name: str
    arg_type: StringArgType

@dataclass
class TranslatedString():
    """Container for translated string variations."""
    key: str
    strings: List[str]


def pl(number: int | float, singular: str, plural: str):
    """Pluralization helper function."""
    if not isinstance(number, (int, float)):
        number = float(number)
    if number == 1:
        return singular
    return plural

def unping(in_str: str):
    """Prevent pings in messages by adding invisible characters."""
    out = []
    for word in in_str.split():
        if len(word) < 3:
            out.append(word)
        elif len(word) < 6:
            out.append(f"\U000e0000{word}")
        else:
            a = word[:-2]
            b = word[-2:]
            out.append(f"{a}\U000e0000{b}")
    return ' '.join(out)

def pickrand(*args):
    """Pick a random argument."""
    return random.choice(args)

def to_str(obj):
    if isinstance(obj, float):
        if obj.is_integer():
            obj = int(obj)
        obj = f"{obj:,}"
    elif isinstance(obj, int):
        obj = f"{obj:,}"
    else:
        obj = str(obj)
    return obj

def round_skill_bonuses(text: str) -> str:
    """Round skill bonuses like "[+0.42000002]" to two decimals, as the game does for other stats."""
    def _round(mo: re.Match) -> str:
        rounded = f"{float(mo.group(1)):.2f}".rstrip("0").rstrip(".")
        return f"[+{rounded}]"
    return SKILL_BONUS.sub(_round, text)


_SPLIT_KEYS = {"a", "b", "c", "s", "i", "oc", "or"}


def _wrap(value: int, bits: int) -> int:
    value &= (1 << bits) - 1
    return value - (1 << bits) if value >> (bits - 1) else value


def decode_obscured(arg):
    """The number in an obscured game value the game sent as its struct instead of as a number.

    The game keeps some stats (skill levels among them) in ObscuredIntSplit, ObscuredLongSplit and
    ObscuredFloatSplit, from Core/Obscured/ObscuredSplits.cs. Passed to SendReply as they are, they reach
    the wire as {"a": ..., "b": ..., "c": ..., "s": ..., "i": ..., "oc": ..., "or": ...} (the float adds "k").
    RavenBot turns that into indented JSON, and its line break cuts the chat message short.
    Anything else comes back unchanged.
    """
    if not isinstance(arg, dict):
        return arg
    keys = set(arg)
    a, b = arg.get("a"), arg.get("b")
    if not (isinstance(a, int) and isinstance(b, int)):
        return arg
    if keys == _SPLIT_KEYS:
        # int split: partA + partB as an int; a long split's parts don't both fit in 32 bits
        if all(-2**31 <= v < 2**31 for v in (a, b)):
            return _wrap(a + b, 32)
        return _wrap(a + b, 64)
    if keys == _SPLIT_KEYS | {"k"} and isinstance(arg.get("k"), int):
        bits = (a ^ b ^ arg["k"]) & 0xFFFFFFFF
        value = struct.unpack("<f", bits.to_bytes(4, "little"))[0]
        return float(f"{value:.6g}")
    return arg


class RavenfallLocalization:
    """Handles string localization and translation for Ravenfall bot."""
    
    def __init__(self, definitions_path: str = 'definitions.yaml', strings_path: str = None):
        """Initialize the localization system with paths to definition and string files."""
        self.definitions_path = definitions_path
        self.strings_path = strings_path
        
        # Initialize storage
        self.strings: List[Match] = []
        self.strings_dict: Dict[str, Match] = {}
        self.simple_matches: Dict[str, Match] = {}
        self.regex_matches: List[Match] = []
        self.translated_strings: Dict[str, TranslatedString] = {}
        
        # Load definitions and translations. A broken file at startup is logged
        # and leaves that part empty, so one bad edit doesn't stop the bot.
        try:
            self.load_definitions()
        except Exception:
            logger.exception(f"Could not load definitions from {self.definitions_path}")
            self._set_definitions({})
        try:
            self.load_translations()
        except Exception:
            logger.exception(f"Could not load translations from {self.strings_path}")


    @staticmethod
    def _read_yaml_mapping(path: str) -> dict:
        """Parse a YAML file whose top level must be a mapping."""
        yaml = YAML()
        with open(path, 'r', encoding="utf-8") as f:
            data = yaml.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"{path}: top level is {type(data).__name__}, expected a mapping")
        return data


    def _set_definitions(self, defs: dict):
        """Build the matchers from parsed definitions and swap them in.

        Everything is built first, so an error leaves the current matchers in place.
        """
        strings: List[Match] = []
        simple_matches: Dict[str, Match] = {}
        regex_matches: List[Match] = []
        strings_dict: Dict[str, Match] = {}

        # Load string definitions
        for key, match_str in defs.items():
            if isinstance(match_str, yamllib.CommentedSeq):
                for sub_match_str in match_str:
                    strings.append(Match(key, sub_match_str))
            else:
                strings.append(Match(key, match_str))

        # Index strings for faster lookup
        for matcher in strings:
            if matcher.key in simple_matches:
                if matcher.key != "-":
                    raise Exception(f"Duplicate key '{matcher.key}'!")
            if matcher.regex is None:
                simple_matches[matcher.match_string] = matcher
            else:
                regex_matches.append(matcher)

        # Add default bot strings to the strings dict
        for key, value in _default_bot_strings.items():
            strings.append(Match(key, value))

        # Create a dictionary for quick lookup by key
        for a in strings:
            strings_dict[a.key] = a

        self.strings = strings
        self.simple_matches = simple_matches
        self.regex_matches = regex_matches
        self.strings_dict = strings_dict


    def load_definitions(self):
        """Load string definitions from YAML file.

        Raises on a bad file and keeps the definitions already loaded.
        """
        self._set_definitions(self._read_yaml_mapping(self.definitions_path))


    def load_translations(self):
        """Load string translations from YAML file.

        Raises on a bad file and keeps the translations already loaded.
        """
        if self.strings_path is None:
            logger.debug("No strings file was loaded")
            return
        if not os.path.exists(self.strings_path):
            logger.warning(f"Strings file not found: {self.strings_path}")
            return

        defs = self._read_yaml_mapping(self.strings_path)

        translated_strings: Dict[str, TranslatedString] = {}
        for key, trans_str in defs.items():
            strs = []
            if isinstance(trans_str, yamllib.CommentedSeq):
                strs = [x for x in trans_str]
            elif isinstance(trans_str, str):
                strs = [trans_str]
            translated_strings[key] = TranslatedString(key, strs)
        self.translated_strings = translated_strings
    
    def _fill_args(self, in_str: str, in_args: List, named_args: Dict[str, str] = {}) -> str:
        """Fill in arguments in a format string."""
        expl_args = {}
        for a in FSTRINGS.findall(in_str):
            expl_args[a] = ''
        for argname, argvalue in zip(expl_args, in_args):
            expl_args[argname] = to_str(argvalue)
        expl_args.update(named_args)
        return in_str.format_map(expl_args)
    
    def identify_string(self, in_str: str):
        if in_str in self.simple_matches:
            return self.simple_matches[in_str]
        else:
            for m in self.regex_matches:
                if m.regex.match(in_str):
                    return m
        return None

    def translate_string(self, in_str: str, in_args: List, match: 'Match' = None, additional_args: Dict[str, str] = {}, key: str | None = None) -> str:
        """
        Translate a string using the loaded definitions and translations.

        Args:
            in_str: The input string to translate
            in_args: List of arguments to use for formatting
            key: The translation key to use instead of the matched one, with the matched string's arguments

        Returns:
            str: The translated string
        """
        override_key = key
        if match is None:
            matched = self.identify_string(in_str)
            if matched:
                logger.debug(f"Matched key {matched.key}")
                key = matched.key
            else:
                logger.warning(f"🚨🚨 No matched key for string: {in_str}")
                return f"{self._fill_args(in_str, in_args, additional_args)}"
        else:
            logger.debug(f"Using key {match.key}")
            matched = match
            key = match.key
        if override_key:
            key = override_key

        translation = None
        if key in self.translated_strings:
            translation = self.translated_strings[key]
            
        if translation is None:
            logger.info(f"No translation for {key}")
            return self._fill_args(in_str, in_args)
            
        if not translation.strings:
            return ""
            
        translation_string = random.choice(translation.strings)
        return matched.translate(translation_string, in_str, in_args, additional_args)
    
    def s(self, in_str: str, **kwargs) -> str:
        """
        Shorthand method to get a translated string with named arguments.
        
        Args:
            in_str: The input string to translate
            **kwargs: Named arguments for formatting
            
        Returns:
            str: The translated string
        """
        return self.translate_string(in_str, [], additional_args=kwargs)
        
    
    def getstr(self, key: str, args: Dict[str, str] = None) -> str:
        """
        Get a translated string by key with the given arguments.
        
        Args:
            key: The key of the string to retrieve
            args: Dictionary of arguments to format the string with
            
        Returns:
            str: The translated and formatted string
            
        Raises:
            ValueError: If the key is not found or no translation is available
        """
        if args is None:
            args = {}
            
        if key not in self.strings_dict:
            raise ValueError(f"String key not found: {key}")
            
        matcher = self.strings_dict[key]
        default_str = ""
        trans_str = ""
        
        logger.debug(f"Matched key {key}")
        
        # Get translated string if available
        if key in self.translated_strings:
            if not self.translated_strings[key].strings:
                return ""
            trans_str = random.choice(self.translated_strings[key].strings)
        else:
            logger.warning(f"No translation for {key}")
        
        # Get default string if available
        if key in _default_bot_strings:
            default_str = _default_bot_strings[key]
        
        # Validate we have at least one string to work with
        if not default_str and not trans_str:
            raise ValueError(f"No string found for key: {key}")
        
        # Use default string if no translation is available
        if not trans_str:
            trans_str = default_str
            
        return matcher.translate(trans_str, default_str, args)

class Match:
    def __init__(self, key: str, match_string: str = ""):
        self.key = key
        self.match_string = match_string
        self.arguments: List[StringArg] = []
        regex_str_build = ['^']
        orig_str_build = []
        has_regex = False
        for mo in MATCH_DEF_TOKENIZER.finditer(match_string):
            kind = mo.lastgroup
            value = mo.groupdict()[kind]
            match kind:
                case "nothing":
                    regex_str_build.append(re.escape(value))
                    orig_str_build.append(value)
                case "parsed":
                    name = value
                    matcher = ".+"
                    split = value.split(":", 1)
                    if len(split) == 2:
                        name, matcher = split
                    self.arguments.append(StringArg(
                        name, StringArgType.PARSED
                    ))
                    regex_str_build.append(
                        f"({matcher})"
                    )
                    orig_str_build.append("{%s}" % name)
                    has_regex = True
                case "given":
                    self.arguments.append(
                        StringArg(value, StringArgType.GIVEN)
                    )
                    regex_str_build.append(re.escape("{%s}" % value))
                    orig_str_build.append("{%s}" % value)
                case _:
                    logger.error("Unexpected match group in string pattern")
                    assert False, "Unexpected match group in string pattern"
        self.regex = None
        if has_regex:
            regex_str_build.append("$")
            self.regex = re.compile("".join(regex_str_build))
            self.match_string = "".join(orig_str_build)
            # print(self.regex)
            # print(self.match_string)
    
    def extract_args(self, rf_string: str, rf_args: List):
        # expl_args = [x for x in self.arguments if x.arg_type == StringArgType.GIVEN]
        expl_args = {}
        for a in FSTRINGS.findall(rf_string):
            # ordered set
            expl_args[a] = None
        impl_args = [x.name for x in self.arguments if x.arg_type == StringArgType.PARSED]
        mapped_args = {}
                
        if len(impl_args) > 0:
            groups = self.regex.findall(rf_string)
            if len(groups) == 1:
                if isinstance(groups[0], str):
                    mapped_args[impl_args[0]] = groups[0]
                else:
                    for idx, g in enumerate(groups[0]):
                        mapped_args[impl_args[idx]] = g
            else:
                raise ValueError("Input string may not match this matcher")
            
        for idx, argname in enumerate(expl_args):
            mapped_args[argname] = rf_args[idx]

        return mapped_args
            
    def translate(self, trans_string: str, rf_string: str, rf_args: List | Dict, additional_args: Dict[str, str] = {}) -> str:
        if isinstance(rf_args, Dict):
            mapped_args = rf_args
        else:
            mapped_args = self.extract_args(rf_string, rf_args)
        mapped_args.update(additional_args)
        def fill(string):
            return self.translate(string, rf_string, rf_args, additional_args)
        str_a = trans_string
        str_b = ""
        eval_globals = {}
        eval_globals.update(mapped_args)
        eval_globals.update({
            "pl": pl,
            "llb": "{{",
            "rrb": "}}",
            "pick": pickrand,
            "unping": unping,
            "fill": fill
        })
        while str_a != str_b:
            string_build = []
            for mo in TRANSLATE_TOKENIZER.finditer(str_a):
                kind = mo.lastgroup
                value = mo.groupdict()[kind]
                match kind:
                    case "nothing":
                        string_build.append(value)
                    case "given":
                        if value in mapped_args:
                            a = to_str(mapped_args[value])
                            string_build.append(a)
                        else:
                            string_build.append("{%s}" % value)
                    case "eval":
                        try:
                            logger.debug(f"Evaluating expression: {value}")
                            eval_out = eval(value, eval_globals)
                        except Exception as e:
                            logger.error(f"Evaluation failed for expression '{value}': {e}")
                            eval_out = "(?)"
                        string_build.append(to_str(eval_out))
            str_b = "".join(string_build)
                
            str_a, str_b = (str_b, str_a)

        # while str_a != str_b:
        #     str_b = str_a.format_map(mapped_args)
        #     str_a, str_b = (str_b, str_a)
        return str_b
    
    def __repr__(self):
        return f"Match({self.key})"


class BotString:
    """Container for bot string constants."""
    RAVENFALL_CONNECTED = "Connected to Ravenfall!"
    RAVENFALL_CONNECTED_WITHOUT_SESSION = "Connected to Ravenfall without session info... Please restart the bot or Ravenfall."
    RAVENFALL_NOT_CONNECTED = "Not connected to Ravenfall!"
    QUERY_PUBSUB = "yes there definitely is a pubsub here mhm"
    RELOADED_STRINGS = "Reloaded strings."
    ERROR = "bruh Error."
    TRAVEL_FAILED_INVALID_ISLAND = "You cannot travel to {query}. You can travel to Home, Away, Ironhill, Kyo, Heim, Atria, or Eldara."
    TRAVEL_ISLAND_MISSING = "Please specify an island to teleport to."
    NOT_PERMITTED = "NOPERS"
    NO_DUNGEONS_OR_RAIDS_AVAILABLE = "There are no active dungeons or raids at the moment."
    GAME_BUG_BROKE_THIS_COMMAND = "Game is bugged so this command is broken. aga"
    TOGGLE_UNSPECIFIED = "You need to specify what to toggle. (Options: helm or pet)"
    TOGGLE_FAILED = "{item} cannot be toggled."
    EXP_FAIL_NO_NUMBER = "Please enter a number."
    DUEL_FAIL_NO_ARGS = "To duel a player you need to specify their name. ex: '!duel JohnDoe', to accept or decline a duel request use '!duel accept' or '!duel decline'. You may also cancel an ongoing request by using '!duel cancel'"
    KICK_ARENA_FAIL_NO_ARGS = "Specify a player to kick."
    ADD_ARENA_FAIL_NO_ARGS = "Specify a player to kick."
    RAIDWAR_FAIL_NO_ARGS = "Enter a valid Twitch username."
    ITEM_NOT_IN_INVENTORY = "You do not have any {query}."
    ITEM_SEARCH_FAIL_NO_ITEM = "Please include an item name."
    ITEM_SEARCH_FAIL_NO_RESULT = "No results for '{query}'"
    ITEM_SEARCH_FAIL_NO_RESULT_SUGGEST = "Couldn't find '{query}', did you mean {suggestions}?"
    ITEM_FAIL_NO_VALID_ARGS = "uuh No valid item names were provided."
    ITEM_FAIL_NO_VALID_ARGS_SUGGEST = "uuh No valid item names were provided. (Did you mean {suggestions}?)"
    ITEMS = "You have {items}."
    EQUIP_FAIL_NO_ARGS = "You have to use {prefix}equip <item name> or {prefix}equip all for equipping your best items."
    UNEQUIP_FAIL_NO_ARGS = "You have to use {prefix}unequip <item name> or {prefix}unequip all for equipping your best items."
    GIFT_FAIL_NO_ARGS = "{prefix}gift <user> <item> (optional: amount)."
    TRAIN_FAIL_NO_ARGS = "You need to specify a skill to train, currently supported skills: all, atk, def, str, magic, ranged, fishing, cooking, woodcutting, mining, crafting, farming, healing, gathering, alchemy or !sail for sailing."
    TRAIN_FAIL_INVALID_ARG = "You cannot train '{query}'"
    TRAIN_SLAYER = "Join raids and dungeons to train Slayer!"
    ITEM_FAIL_MISSING_ITEM_NAME = "Please specify an item name."
    CRAFT_FAIL_ITEMS_NOT_LOADED = "Awkward Items have not been loaded yet. Wait a bit or ping abrokecube about it."
    CRAFT_FAIL_AMBIGUOUS_NUMBER = "uuh Please place an amount before the first item or after the last item to remove ambiguity. (I don't know if '{mysteryNumber}' is for the item before it or the item after it.)"
    CRAFT_FAIL_UNCRAFTABLE = "One item cannot be crafted."
    CRAFT_FAIL_MANY_NUMBER_UNCRAFTABLE = "{itemCount} items cannot be crafted."
    CRAFT_FAIL_MANY_UNCRAFTABLE = "{items} cannot be crafted."
    CRAFT_FAIL_CONTINUE_MANY = "Respond with yes to continue without these items."
    CRAFT_FAIL_CONTINUE = "Respond with yes to continue without this item."
    CRAFT_FAIL_MANY_ITEMS_MISSING_SKILLS_NUMBER = "{itemCount} items cannot be crafted because of missing skill requirements. You need {skills}."
    CRAFT_FAIL_MANY_MISSING_SKILLS = "{items} cannot be crafted because of missing skill requirements. You need {skills}."
    CRAFT_FAIL_ITEM = "Unable to craft {item}."
    CRAFT_FAIL_MANY_ITEMS = "Unable to craft items."
    CRAFT_FAIL_MISSING_INGREDIENTS_NUMBER = "You are missing {ingredientCount} ingredients!"
    CRAFT_FAIL_MISSING_INGREDIENTS = "You are missing {ingredients}!"
    CRAFT_FAIL_MISSING_INGREDIENTS_CRAFTABLE = "Respond with yes to craft these ingredients."
    CRAFT_PROCESSING_MANY_NUMBER = "Crafting {itemCount} items..."
    ENCHANT_REPLACE_FAIL_NO_RECENT_ITEMS = "You have not enchanted any items recently."
    ENCHANT_REPLACE_FAIL_TIMEOUT = "It has been more than 5 minutes since you enchanted '{item}', to avoid disenchanting by mistake you have to use '{prefix} disenchant last' to continue."
    COUNT_FAIL_NO_ARGS = "You must specify an item. Use {prefix}items (item name) or {prefix}count (item name)"

# Python black magic
_default_bot_strings: Dict[str, str] = {}
for key, value in BotString.__dict__.items():
    if "__" in key:
        continue
    new_key = "bot_" + key.lower()
    _default_bot_strings[new_key] = value
    setattr(BotString, key, new_key)

def _test():
    """Test function for the localization system."""
    logger.basicConfig(
        level=logger.DEBUG,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=[
            logger.StreamHandler(),
        ]
    )
    # Example test cases
    test_input = "You have {scrollCount} scrolls, for a total multiplier of 60x! Use those {scrollCount} scrolls wisely! when the {a} does {b} and {c}"
    test_translate = "{scrollCount} scrolls? {multAmount} multiplier? Wowee! I love using {{pl(scrollCount, 'my scroll', 'all of my {scrollCount} scrolls', False)}}! {ffstringTest}"
    test_args = [1, 1, 2, 3]
    
    # Initialize the localization system
    loc = RavenfallLocalization()
    
    # Example usage
    try:
        # Example of using translate_string
        result = loc.translate_string(
            "{type0}: {playerName0}, {playerName1} ({playerStats0})",
            ["Mining", "Player1", "Lvl 99"]
        )
        print("Translated string:", result)
        
        # Example of using getstr with bot strings
        bot_msg = loc.getstr(
            BotString.RAVENFALL_CONNECTED,
            {"prefix": "!"}
        )
        print("Bot message:", bot_msg)
        
    except Exception as e:
        logger.error(f"Error: {e}", exc_info=True)

if __name__ == "__main__":
    _test()