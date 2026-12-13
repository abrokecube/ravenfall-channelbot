"""Handlers: one function per allowed RavenBot command.

Each handler reproduces the parsing of the RavenBot source (the git clone at
"C:/Users/borkedcube/sof ware/ravenfall src/RavenBot-git", cited per handler) and returns the
game message `RavenfallApi.cs` would have sent. Argument validation is ours and
stricter than RavenBot on purpose: subcommands match the exact first word
(RavenBot substring-matches some, e.g. "!dungeon xyz stop" stops - we refuse),
items resolve through ravenpy, counts are capped, and pass-through commands
(the game parses them itself) only accept plain short words.

The `*_FORMS` dicts are the per-form allowlist. A handler refuses through them
rather than with its own judgement, so the streamer flips a form (say
`!tower all`) in one place, in this file.
"""

from __future__ import annotations

from bot.gamecommands.base import (
    ALLOWED,
    DENIED,
    UNDECIDED,
    CommandRefused,
    GameCommand,
    TranslateContext,
    minimal_user,
)
from bot.gamecommands.parsers import (
    MAX_COIN_COUNT,
    MAX_CRAFT_COUNT,
    MAX_ITEM_COUNT,
    MAX_SCROLL_COUNT,
    MAX_TASK_LEVEL,
    SAILABLE_ISLANDS,
    TELEPORT_ISLANDS,
    check_query,
    parse_count,
    player_name,
    resolve_item,
    selector_or_none,
    split_count,
)

# ---------------------------------------------------------------------------
# Form tables. Handlers below read these, so a state here is the one place to
# flip a single form of a command. Keys: "" is the bare command, a word is the
# exact first word after it, "<arg>"/"<target>"/"<args>" any arguments at all.
# ---------------------------------------------------------------------------

DUNGEON_FORMS = {
    "": ALLOWED,                # join once
    "skill": ALLOWED,          # show the skill trained in dungeons
    "skill <style>": ALLOWED,   # set it (or reset/clear)
    "start": DENIED,            # dungeon_force, opens a dungeon
    "force": DENIED,
    "stop": DENIED,             # dungeon_stop, streamer/mod only
    "proceed": DENIED,          # dungeon_proceed, admin tool
    "next": DENIED,             # "next room"
    "kill": DENIED,             # "kill boss"
    "join": DENIED,             # RavenBot sends nothing for a bare "join" and
    "auto": DENIED,             # auto-joins with a value (dungeon_auto)
}

RAID_FORMS = {
    "": ALLOWED,                # join once
    "skill": ALLOWED,
    "skill <style>": ALLOWED,
    "start": DENIED,            # raid_force
    "force": DENIED,
    "stop": DENIED,             # raid_stop, streamer/mod only
    "kill": DENIED,             # "kill boss"
    "join": DENIED,
    "auto": DENIED,
    # any other argument would be a streamer name (raid_streamer): denied
}

ARENA_FORMS = {
    "": ALLOWED,                # join
    "join": ALLOWED,
    "leave": ALLOWED,
    "start": DENIED,            # arena_begin, streamer/mod only
    "begin": DENIED,
    "cancel": DENIED,           # arena_end
    "end": DENIED,
    "kick": DENIED,             # arena_kick
    "add": DENIED,              # arena_add
}

HERO_FORMS = {
    # QuestChat.Hero: "" or join joins the fight; the numbers are boon votes
    "": ALLOWED,
    "join": ALLOWED,
    "fight": ALLOWED,
    "heal": ALLOWED,
    "taunt": ALLOWED,
    "cheer": ALLOWED,
    "revive": ALLOWED,
    "res": ALLOWED,
    "up": ALLOWED,
    "1": ALLOWED,
    "2": ALLOWED,
    "3": ALLOWED,
    "elite": ALLOWED,           # costs the sender 1500 coins
    "start": DENIED,            # streamer only
    "end": DENIED,              # streamer only
    "stop": DENIED,             # the game treats it like end (QuestChat.Hero)
}

RAVEBRIDGE_FORMS = {
    # QuestChat.Ravebridge: bare (or join) joins while it is open
    "": ALLOWED,
    "join": ALLOWED,
    "leave": ALLOWED,
    "back": ALLOWED,
    "follow": ALLOWED,
    "fight": ALLOWED,
    "heal": ALLOWED,
    "revive": ALLOWED,
    "res": ALLOWED,
    "up": ALLOWED,
    "status": ALLOWED,
    "info": ALLOWED,
    "end": ALLOWED,             # the game still asks for streamer/mod flags
    "start": DENIED,             # streamer/mod only
    "open": DENIED,
    "stop": ALLOWED,             # only stops helping the hero (QuestChat.Ravebridge)
}

# v0.9.8.4a !tower rush: the whole climbing group fights the beaten bosses one
# after another, so starting, voting for, stopping and skipping one are denied
# like "all"; these read it only.
TOWER_RUSH_WORDS = frozenset(("rush", "bossrush"))
TOWER_RUSH_ALLOWED = frozenset(("info", "status", "time"))

TOWER_DENIED_FIRST_WORDS = frozenset((
    "close", "quit", "end", "stop",   # all close the tower (TowerCommand.cs)
    "all", "everyone", "group",       # moves the whole climbing group
    "auto", "autojoin",               # a game form since v0.9.8 (!auto tower,
                                      # per character and free); stays denied
                                      # with the rest of the auto joins
))

BOAT_FORMS = {
    "": ALLOWED,                # where your boat is
    "invite": ALLOWED,
    "join": ALLOWED,
    "accept": ALLOWED,
    "decline": ALLOWED,
    "leave": ALLOWED,
    "list": ALLOWED,            # what each boat needs
    "build": ALLOWED,           # has the shipwright build one
    "buy": ALLOWED,
    "look": ALLOWED,            # boat looks
    "looks": ALLOWED,
    "hull": ALLOWED,            # the look-setting slots (BoatLook.Slots)
    "front": ALLOWED,
    "middle": ALLOWED,
    "back": ALLOWED,
    "figurehead": ALLOWED,
    "ram": ALLOWED,
    "sails": ALLOWED,
    "sail": ALLOWED,
    "flag": ALLOWED,
    "wood": ALLOWED,
    "planks": ALLOWED,
}

SHOP_FORMS = {
    "": ALLOWED,                # the streamer's tavern shelves
    "list": ALLOWED,
    "remove": DENIED,           # streamer admin forms
    "price": DENIED,
    "report": DENIED,
}

TITLE_FORMS = {"": ALLOWED, "<arg>": ALLOWED}
LOADOUT_FORMS = {"": ALLOWED, "<args>": ALLOWED}
BIG_FORMS = {"": ALLOWED, "<target>": DENIED}
SMALL_FORMS = {"": ALLOWED, "<target>": DENIED}
# A target points the stream's camera at someone or somewhere else: RavenBot
# only lets moderators do it (VIPs for an island), so it stays denied.
SHOW_FORMS = {"": ALLOWED, "<target>": DENIED}
WEATHER_FORMS = {"": ALLOWED, "<arg>": DENIED}

# Combat skills a dungeon/raid style can be set to: the game's SkillUtilities
# ParseSkill accepts these words (Skills.cs); anything else is refused.
COMBAT_STYLE_WORDS = frozenset((
    "attack", "atk", "att",
    "defense", "def",
    "strength", "str",
    "ranged",
    "magic", "mage",
    "healing", "heal",
    "all", "melee", "health", "hp", "vitality", "vit",
))

# RavenBot's TrainCommandProcessor prefix tables, lowercased.
# GetCombatTypeFromString -> PlayerTask.Fighting
_TRAIN_COMBAT_PREFIXES = ("atk", "att", "def", "str", "all", "magic", "ranged", "heal")
# GetSkillTypeFromString -> the named PlayerTask
_TRAIN_SKILL_PREFIXES = {
    "wood": "Woodcutting", "chop": "Woodcutting", "wdc": "Woodcutting", "chomp": "Woodcutting",
    "fish": "Fishing", "fsh": "Fishing", "fist": "Fishing",
    "cook": "Cooking", "ckn": "Cooking",
    "craft": "Crafting",
    "mine": "Mining", "min": "Mining",
    "farm": "Farming", "fm": "Farming",
    "gath": "Gathering",
    "alch": "Brewing", "brew": "Brewing",
}

# "!use <category> book <skill>": the game's ExperienceBooks.UseAsync takes
# these words plus a skill and a number (ExperienceBooks in UseItem.cs).
_BOOK_WORDS = frozenset((
    "book", "books", "of", "on", "for", "to", "the", "a",
    "small", "little", "medium", "middle", "large", "big", "all", "max",
    "combat", "fighting", "battle",
    "gathering", "gather", "resource",
    "artisan", "production", "artisans",
    "adventure", "adventurer", "adventures",
    "attack", "defense", "strength", "health", "vitality", "ranged", "magic",
    "healing", "woodcutting", "mining", "fishing", "farming", "crafting",
    "cooking", "alchemy", "slayer", "sailing", "taming",
))

# The whole lowercased query for a bottle or a map, as the game's BottleUse
# word lists accept them (BottleUse.cs).
_BOTTLE_OR_MAP_QUERIES = frozenset((
    "bottle", "bottles", "message", "messages", "message in a bottle",
    "messages in a bottle", "message in bottle", "note", "a bottle",
    "map", "maps", "treasure map", "treasure maps", "treasure", "a map",
    "the map", "treasuremap",
))

# Words allowed in "!use exp scroll ..." (the game's UseItem.cs redirects any
# exp+scroll query to UseExpMultiplierScroll and pulls the number out itself).
_EXP_SCROLL_WORDS = frozenset(("exp", "scroll", "scrolls", "max", "all"))

# !equip's non-item arguments (EquipCommandProcessor.cs help text).
# "daggers"/"dagger" (v0.9.8.4a) put on the best pair, unless the character owns
# an item by that exact name (EquipItem.IsDaggersWord).
EQUIP_KEYWORDS = frozenset(("all", "tank", "melee", "ranger", "mage", "healer", "daggers", "dagger"))

# v0.9.8 dual wield: the prefixes the game's EquipItem accepts before the
# item name (EquipItem.cs).
EQUIP_OFFHAND_PREFIXES = frozenset(("offhand", "off-hand", "oh"))


def _refuse_form(name: str, form: str, forms: dict[str, str]) -> None:
    """Refuse a form the table does not allow; unknown forms are refused too."""
    state = forms.get(form)
    if state is None:
        raise CommandRefused(f"'{form}' is not a !{name} subcommand")
    if state != ALLOWED:
        raise CommandRefused(f"!{name} {form} is not allowed")


def _form_state(forms: dict[str, str], form: str, default: str = DENIED) -> str:
    return forms.get(form, default)


# ---------------------------------------------------------------------------
# Read-only info commands
# ---------------------------------------------------------------------------

def _stats(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # StatsCommandProcessor.cs -> RequestPlayerStatsAsync(player, cmd.Arguments);
    # the game's PlayerStats.cs resolves the words as an inventory item, an
    # item, a player or a skill.
    return GameCommand("player_stats", selector_or_none(words))


def _equipment(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # EquipmentCommandProcessor.cs -> RequestPlayerEquipmentStatsAsync(player,
    # cmd.Arguments); the game's PlayerEq.cs takes a gear kind (weapon, ranged...).
    return GameCommand("player_eq", selector_or_none(words))


def _resources(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # ResourcesCommandProcessor.cs ignores arguments.
    return GameCommand("player_resources", {})


def _town_resources(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # TownResourcesCommandProcessor.cs ignores arguments.
    return GameCommand("town_resources", {})


def _highest(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # HighestSkillCommandProcessor.cs -> RequestHighestSkillAsync(player, cmd.Arguments).
    return GameCommand("highest_skill", selector_or_none(words))


def _highscore(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # HighscoreSkillCommandProcessor.cs -> RequestHighscoreAsync(player, cmd.Arguments).
    return GameCommand("highscore", selector_or_none(words))


def _island_info(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # IslandInfoCommandProcessor.cs ignores arguments (the website suggests a
    # player target; the bot sends none and the game answers for the sender).
    return GameCommand("island_info", {})


def _training_info(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # TrainingInfoCommandProcessor.cs ignores arguments.
    return GameCommand("train_info", {})


def _loot(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # LootCommandProcessor.cs -> GetLootAsync(player, cmd.Arguments?.Trim());
    # the game's GetLoot.cs filters by raid/dungeon/item/time or clears.
    return GameCommand("get_loot", selector_or_none(words))


def _scrolls(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # ScrollsCommandProcessor.cs -> GetScrollCountAsync(player).
    return GameCommand("scrolls_count", {})


def _inspect(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # InspectCommandProcessor.cs -> InspectPlayerAsync(player): with a name, the
    # *target* is the message's sender (sender_name) and the content is Empty.
    if not words:
        return GameCommand("inspect", {})
    if len(words) > 1:
        raise CommandRefused(f"!{name} takes one player name")
    return GameCommand("inspect", {}, sender_name=player_name(words[0]))


def _online(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # PlayerCountCommandProcessor.cs -> PlayerCountAsync(player).
    return GameCommand("player_count", {})


def _multiplier(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # MultiplierCommandProcessor.cs -> GetMaxMultiplierAsync(player).
    return GameCommand("multiplier", {})


def _rested(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # RestedCommandProcessor.cs -> GetRestedStatusAsync(player).
    return GameCommand("rested_status", {})


def _version(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # VersionCommandProcessor.cs -> GetClientVersionAsync(player).
    return GameCommand("client_version", {})


def _villagers(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # VillagersCommandProcessor.cs -> GetVillagersInfoAsync(player).
    return GameCommand("villagers", {})


def _dps(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # DpsCommandProcessor.cs -> GetDpsAsync(player).
    return GameCommand("dps", {})


def _tokens(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # StreamerTokenProcessor.cs -> GetStreamerTokenCountAsync(player).
    return GameCommand("token_count", {})


def _status(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # StatusCommandProcessor.cs -> GetStatusEffectsAsync(player, cmd.Arguments).
    return GameCommand("get_status_effects", selector_or_none(words))


def _weather(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # WeatherCommandProcessor.cs -> SetWeatherAsync(player, args?.Trim()): with
    # no argument the game tells the weather; changing it is streamer-only and
    # denied here (RavenBot would pass any word straight through).
    _refuse_form(name, "" if not words else "<arg>", WEATHER_FORMS)
    return GameCommand("set_weather", "")


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------

def _disenchant(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # DisenchantItemCommandProcessor.cs answers empty arguments with a chat
    # reply only; the game's DisenchantItem.cs also takes "last".
    if not words:
        raise CommandRefused(f"!{name} needs an item")
    if len(words) == 1 and words[0].lower() == "last":
        return GameCommand("disenchant", "last")
    return GameCommand("disenchant", resolve_item(words).name)


def _value(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # ValueItemCommandProcessor.cs -> ValueItemAsync(player, cmd.Arguments);
    # empty arguments are answered with a chat reply only.
    if not words:
        raise CommandRefused(f"!{name} needs an item")
    return GameCommand("value_item", resolve_item(words).name)


def _requirement(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # CraftRequirementCommandProcessor.cs -> CraftRequirementAsync(player, cmd.Arguments).
    if not words:
        raise CommandRefused(f"!{name} needs an item")
    return GameCommand("req_item", resolve_item(words).name)


def _count(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # ItemCountCommandProcessor.cs -> CountItemAsync(player, cmd.Arguments).
    if not words:
        raise CommandRefused(f"!{name} needs an item")
    return GameCommand("get_item_count", resolve_item(words).name)


def _usage(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # ItemUsageCommandProcessor.cs -> GetItemUsageAsync(player, cmd.Arguments).
    if not words:
        raise CommandRefused(f"!{name} needs an item")
    return GameCommand("item_usage", resolve_item(words).name)


def _examine(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # ExamineItemProcessor.cs -> ExamineItemAsync(player, cmd.Arguments): bare
    # (null content) or "last" examine the most recently received item, says
    # the game's ExamineItem.cs.
    if not words:
        return GameCommand("examine_item", None)
    if len(words) == 1 and words[0].lower() == "last":
        return GameCommand("examine_item", "last")
    return GameCommand("examine_item", resolve_item(words).name)


def _enchant(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # EnchantCommandProcessor.cs: "remove cooldown"/"clear cooldown"/"remove cd"/
    # "clear cd" clear the enchantment cooldown, "cooldown"/"cd" ask for it,
    # "remove <item>" disenchants, anything else is the item to enchant. The
    # game's EnchantItem.cs additionally strips a "replace" word (re-enchant)
    # and "req"/"requirement" words (ask the cost), and DisenchantItem.cs
    # takes "" (via "!enchant remove") and "last" as the last enchanted item.
    if not words:
        raise CommandRefused(f"!{name} needs an item")
    joined = " ".join(words).lower()
    if joined in ("remove cooldown", "clear cooldown", "remove cd", "clear cd"):
        return GameCommand("clear_enchantment_cooldown", {})
    if joined in ("cooldown", "cd"):
        return GameCommand("enchantment_cooldown", {})
    first = words[0].lower()
    if first == "remove":
        # "!enchant remove" alone disenchants the last enchanted item.
        return GameCommand("disenchant", "" if len(words) == 1 else resolve_item(words[1:]).name)
    if first == "replace" and len(words) > 1:
        return GameCommand("enchant", f"replace {resolve_item(words[1:]).name}")
    if first in ("req", "requirement", "requirements") and len(words) > 1:
        return GameCommand("enchant", f"req {resolve_item(words[1:]).name}")
    return GameCommand("enchant", resolve_item(words).name)


def _use(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # UseItemProcessor.cs passes the whole query; the game's UseItem.cs parses
    # it: bottles and maps (BottleUse), experience books (ExperienceBooks),
    # "exp scroll [n]" -> UseExpMultiplierScroll, "raid/dungeon scroll" ->
    # RaidForce/DungeonForce, and any other item one at a time.
    if not words:
        raise CommandRefused(f"!{name} needs an item")
    lowered = [w.lower() for w in words]
    if lowered[0] in ("snowball", "snowballs"):
        return _snowball_throw(words[1:])
    joined = " ".join(lowered)
    if joined in _BOTTLE_OR_MAP_QUERIES:
        return GameCommand("use_item", " ".join(words))
    if any(w in ("book", "books") for w in lowered):
        for w in lowered:
            if not (w in _BOOK_WORDS or (w.isdigit() and 1 <= int(w) <= 100)):
                raise CommandRefused(f"'{w}' is not a book query word")
        return GameCommand("use_item", " ".join(words))
    if any(w.startswith("scroll") for w in lowered):
        if any(w.startswith("raid") for w in lowered):
            raise CommandRefused("Starting a raid is not allowed")
        if any(w.startswith("dungeon") for w in lowered):
            raise CommandRefused("Starting a dungeon is not allowed")
        if any(w.startswith("tower") or w.startswith("boss") for w in lowered):
            # v0.9.8: a Tower Boss Scroll. The game routes any scroll query with
            # "tower" or "boss" in it to TowerCommand "scroll" (UseItem.cs),
            # the same as !tower scroll, which is an allowed tower form.
            return GameCommand("use_item", " ".join(words))
        if any(w.startswith("exp") for w in lowered):
            for w in lowered:
                if w not in _EXP_SCROLL_WORDS and not (w.isdigit() and 1 <= int(w) <= MAX_SCROLL_COUNT):
                    raise CommandRefused(f"'{w}' is not an exp scroll query")
            return GameCommand("use_item", " ".join(words))
    if any(w.isdigit() for w in lowered):
        # Only scrolls (above) and books take a count; for anything else the
        # number would end up in the item name and fail to resolve.
        raise CommandRefused("That item is used one at a time")
    return GameCommand("use_item", resolve_item(words).name)


def _snowball(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # ROBot's Snowball.cs: "!snowball <name>" is UseItemAsync("snowball <name>").
    return _snowball_throw(words)


def _snowball_throw(words: list[str]) -> GameCommand:
    # v0.9.8.3a, the winter festival: the game's UseItem.cs hands
    # "snowball <name>" to SnowballFight, which throws one Snowball at that
    # player if they are on the same island. (ROBot's !snowball sends this;
    # LocalBot has no !snowball, so on towns it is !use snowball <name>.)
    if len(words) != 1:
        raise CommandRefused("Name one player to throw a snowball at")
    target = player_name(words[0])
    return GameCommand("use_item", f"snowball {target}")


def _exp(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # UseExpMultiplierScrollProcessor.cs -> UseExpMultiplierScrollAsync(player,
    # numOfSubs), one scroll per point. RavenBot registers !exp twice and the
    # ExpMultiplierProcessor (identifier exp_multiplier) wins live; this layer
    # deliberately picks the scroll one instead.
    count = 1
    if words:
        if len(words) > 1:
            raise CommandRefused("Just a number of scrolls")
        count = parse_count(words[0], MAX_SCROLL_COUNT, "scroll count")
    return GameCommand("use_exp_scroll", count)


def _gift(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # GiftItemCommandProcessor.cs -> GiftItemAsync(player, cmd.Arguments); the
    # game's GiftItem.cs parses "<player> <item> <count>" and both coin orders.
    # Policy: only the streamer's own characters may be given anything.
    if len(words) < 2:
        raise CommandRefused(f"!{name} needs a character and an item")
    recipient = player_name(words[0])
    if recipient.lower() not in ctx.owner_characters:
        raise CommandRefused("Only the streamer's own characters can be given things")
    rest = words[1:]
    lowered = [w.lower() for w in rest]
    if "set" in lowered or "sets" in lowered:
        # The game's ItemSetRequest gifting is refused for now (fail closed).
        raise CommandRefused("Gifting item sets is not allowed here")
    if len(rest) == 2 and (lowered[0] in ("coins", "coin") or lowered[1] in ("coins", "coin")):
        count_word = rest[1] if lowered[0] in ("coins", "coin") else rest[0]
        count = parse_count(count_word, MAX_COIN_COUNT, "coin count")
        return GameCommand("gift_item", f"{recipient} coins {count}")
    item_words, count = split_count(rest, MAX_ITEM_COUNT, "item count")
    item = resolve_item(item_words)
    return GameCommand("gift_item", f"{recipient} {item.name} {count}")


def _send(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # SendItemCommandProcessor.cs -> SendItemAsync(player, query); the game's
    # SendItem.cs sends to one of the sender's own characters (its number or
    # its alias), never to another player's account.
    if len(words) < 2:
        raise CommandRefused(f"!{name} needs a character and an item")
    target = words[0]
    if target not in ("1", "2", "3"):
        target = player_name(target)
        if target.lower() not in ctx.owner_characters:
            raise CommandRefused("Only the streamer's own characters can be sent things")
    rest = words[1:]
    lowered = [w.lower() for w in rest]
    if "set" in lowered or "sets" in lowered:
        raise CommandRefused("Sending item sets is not allowed here")
    item_words, count = split_count(rest, MAX_ITEM_COUNT, "item count")
    item = resolve_item(item_words)
    return GameCommand("send_item", f"{target} {item.name} {count}")


# ---------------------------------------------------------------------------
# Crafting and gathering
# ---------------------------------------------------------------------------

def _produce(identifier: str):
    # CraftCommandProcessor.cs, BrewCommandProcessor.cs and CookCommandProcessor.cs
    # pass the trimmed query; the game's ProduceItemCommand.cs lowercases it and
    # handles "" (just train the skill), "status" and "cancel"/"abort", then
    # ResolveItemAndAmount takes the amount before or after the item name.
    def handler(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
        if not words:
            return GameCommand(identifier, None)
        if len(words) == 1 and words[0].lower() in ("status", "cancel", "abort"):
            return GameCommand(identifier, words[0].lower())
        item_words, count = split_count(words, MAX_CRAFT_COUNT, "amount")
        item = resolve_item(item_words)
        return GameCommand(identifier, f"{item.name} {count}")
    return handler


def _skill_target(identifier: str):
    # Gather/Mine/Farm/Chop/FishCommandProcessor.cs pass the query on; the
    # game's handlers pick the one fish/ore/crop/log/gatherable to go for and
    # take empty as "anything my level allows". A partial name such as "willow"
    # is fine there, so this is a validated pass-through, not a lookup.
    def handler(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
        return GameCommand(identifier, selector_or_none(words))
    return handler


# ---------------------------------------------------------------------------
# Combat and events
# ---------------------------------------------------------------------------

def _duel(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # DuelCommandProcessor.cs: exact accept/decline/cancel, otherwise the whole
    # argument is the target's name.
    if not words:
        raise CommandRefused("Name a player to duel, or accept, decline or cancel")
    if len(words) == 1:
        sub = words[0].lower()
        if sub == "accept":
            return GameCommand("duel_accept", {})
        if sub == "decline":
            return GameCommand("duel_decline", {})
        if sub == "cancel":
            return GameCommand("duel_cancel", {})
        target = player_name(words[0])
    else:
        raise CommandRefused("Name one player to duel")
    if ctx.players_in_town and target.lower() not in ctx.players_in_town:
        raise CommandRefused(f"{target} is not in this town")
    user = ctx.find_user(target) if ctx.find_user is not None else None
    return GameCommand("duel", user if user is not None else minimal_user(target))


def _arena(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # ArenaCommandProcessor.cs: bare and "join" join, "leave" leaves; the admin
    # forms (start/begin/cancel/end/kick/add) are denied by the form table.
    form = words[0].lower() if words else ""
    _refuse_form(name, form, ARENA_FORMS)
    if form == "leave":
        return GameCommand("arena_leave", {})
    return GameCommand("arena_join", {})


def _dungeon(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # DungeonCommandProcessor.cs: bare joins; "skill" alone shows the trained
    # dungeon skill and "skill <style>" (or "style <style>") sets it, with
    # reset/clear clearing it. Everything else RavenBot substring-matches; we
    # match the exact first word instead and refuse what it does not name.
    form = words[0].lower() if words else ""
    if form in ("skill", "style") and len(words) > 1:
        _refuse_form(name, "skill <style>", DUNGEON_FORMS)
        style = words[1].lower()
        if style in ("reset", "clear"):
            return GameCommand("dungeon_skill_clear", {})
        if style not in COMBAT_STYLE_WORDS:
            raise CommandRefused(f"'{words[1]}' is not a combat skill")
        return GameCommand("dungeon_skill", words[1])
    _refuse_form(name, form, DUNGEON_FORMS)
    if form == "":
        return GameCommand("dungeon_join", None)
    return GameCommand("dungeon_skill_get", {})


def _raid(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # RaidCommandProcessor.cs, same shape as the dungeon one. Any argument the
    # forms do not name would be a streamer to raid (raid_streamer): denied.
    form = words[0].lower() if words else ""
    if form in ("skill", "style") and len(words) > 1:
        _refuse_form(name, "skill <style>", RAID_FORMS)
        style = words[1].lower()
        if style in ("reset", "clear"):
            return GameCommand("raid_skill_clear", {})
        if style not in COMBAT_STYLE_WORDS:
            raise CommandRefused(f"'{words[1]}' is not a combat skill")
        return GameCommand("raid_skill", words[1])
    # Any argument the forms do not name would be a streamer to raid
    # (raid_streamer) or an unknown word: both denied.
    state = _form_state(RAID_FORMS, form)
    if state != ALLOWED:
        raise CommandRefused(f"!raid {form} is not allowed" if form else "!raid with arguments is not allowed")
    if form == "":
        return GameCommand("raid_join", None)
    return GameCommand("raid_skill_get", {})


def _onsen(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # OnsenCommandProcessor.cs: "leave" leaves, anything else joins. We take
    # the bare command and the exact word "leave" only.
    if not words:
        return GameCommand("onsen_join", {})
    if words[0].lower() == "leave":
        return GameCommand("onsen_leave", {})
    raise CommandRefused(f"'{words[0]}' is not a !{name} subcommand")


def _train(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # TrainCommandProcessor.cs. The argument string is lowercased and split;
    # the first parseable int anywhere becomes the target level and is dropped
    # from the words; the skill is the first word matching a combat or skill
    # prefix, or the first word left; "slay" is answered with a chat reply,
    # "sail" embarks the ferry; combat prefixes send Task "Fighting", skill
    # prefixes the matching PlayerTask, with the matched word as the argument.
    if not words:
        raise CommandRefused("Which skill should be trained?")
    lowered = [w.lower() for w in words]
    joined = " ".join(lowered)

    level = None
    rest = []
    level_word = next((w for w in lowered if _is_int_word(w)), None)
    if level_word is not None:
        level = parse_count(level_word, MAX_TASK_LEVEL, "level")
        rest = [w for w in lowered if w != level_word]
    else:
        rest = list(lowered)
    if not rest:
        raise CommandRefused("Which skill should be trained?")

    skill = next(
        (w for w in rest if _train_combat(w) is not None or _train_skill(w) is not None),
        rest[0],
    )

    if joined.startswith("slay") or skill.startswith("slay"):
        raise CommandRefused("Slayer is trained in raids and dungeons")
    if joined.startswith("sail") or skill.startswith("sail"):
        # EmbarkFerryAsync: !train sail boards the ferry.
        return GameCommand("ferry_enter", {})

    arguments = [skill] + ([str(level)] if level is not None else [])
    combat = _train_combat(skill)
    if combat is not None:
        return GameCommand("task", {"Task": combat, "Arguments": arguments})
    task = _train_skill(skill)
    if task is not None:
        return GameCommand("task", {"Task": task, "Arguments": arguments})
    raise CommandRefused(f"'{skill}' is not a trainable skill")


def _is_int_word(word: str) -> bool:
    return word.isdigit() or (word.startswith("-") and word[1:].isdigit())


def _train_combat(word: str) -> str | None:
    """RavenBot's GetCombatTypeFromString prefixes -> the Fighting task."""
    for prefix in _TRAIN_COMBAT_PREFIXES:
        if word.startswith(prefix):
            return "Fighting"
    return None


def _train_skill(word: str) -> str | None:
    """RavenBot's GetSkillTypeFromString prefixes -> the matching PlayerTask."""
    for prefix, task in _TRAIN_SKILL_PREFIXES.items():
        if word.startswith(prefix):
            return task
    return None


def _big(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # GiantPlayerCommandProcessor.cs -> ScalePlayerAsync(player, 3f); naming
    # another player is streamer/mod only and denied here.
    _refuse_form(name, "" if not words else "<target>", BIG_FORMS)
    return GameCommand("set_player_scale", 3.0)


def _small(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # TinyPlayerCommandProcessor.cs -> ScalePlayerAsync(player, 0.25f); naming
    # another player is streamer/mod only and denied here.
    _refuse_form(name, "" if not words else "<target>", SMALL_FORMS)
    return GameCommand("set_player_scale", 0.25)


def _show(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # ObserveCommandProcessor.cs -> ObservePlayerAsync(player): the target goes
    # in the message *sender*, which a GameCommand (identifier + content)
    # cannot express; a target also needs moderator or VIP flags in the game.
    _refuse_form(name, "" if not words else "<target>", SHOW_FORMS)
    return GameCommand("observe", {})


def _equip(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # EquipCommandProcessor.cs -> EquipAsync(player, args.ToLower()); the game's
    # EquipItem takes an item, "all", a role (tank, melee, ranger, mage, healer)
    # or, since v0.9.8, an off-hand prefix (offhand/off-hand/off hand/oh) plus
    # a one-handed sword or axe for the shield slot (Twin Blades required).
    if not words:
        raise CommandRefused("Use !equip <item>, !equip all or a role")
    first = words[0].lower()
    if len(words) == 1 and first in EQUIP_KEYWORDS:
        return GameCommand("equip", first)
    offhand_words = words[1:] if first in EQUIP_OFFHAND_PREFIXES else (
        words[2:] if len(words) > 1 and first == "off" and words[1].lower() == "hand" else None
    )
    if offhand_words is not None:
        if not offhand_words:
            raise CommandRefused("Use !equip offhand <one-handed sword or axe>")
        item = resolve_item(offhand_words)
        return GameCommand("equip", f"offhand {item.name.lower()}")
    item = resolve_item(words)
    return GameCommand("equip", item.name.lower())


def _outfit(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # OutfitCommandProcessor.cs -> OutfitAsync(player, args.Trim()); the game's
    # OutfitCommand parses save/pin/unpin/auto/upgrade/a skill itself.
    return GameCommand("outfit_command", check_query(words) if words else "")


def _skin(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # SkinCommandProcessor.cs (v0.9.8.4a) -> SkinAsync(player, args.Trim()); the
    # game's SkinCommand lists the looks worn (bare), puts one on (a look's name,
    # as !equip does) or takes one off ("off <slot>"), back into the bag.
    return GameCommand("skin_command", check_query(words) if words else "")


def _pet(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # PetCommandProcessor.cs: bare -> GetPetAsync (RavenBot sends Empty, but the
    # game's GetPet is a ChatBotCommandHandler<string>, so null here), otherwise
    # SetPetAsync(player, args.ToLower()).
    if not words:
        return GameCommand("get_pet", None)
    return GameCommand("set_pet", check_query(words).lower())


def _redeem(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # StreamerTokenReedeemProcessor.cs -> RedeemStreamerTokenAsync(player, args):
    # "<item> [amount]", seasonal tokens or tavern-shelf coins.
    if not words:
        raise CommandRefused(f"!{name} needs an item")
    return GameCommand("redeem_tokens", check_query(words))


def _unequip(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # UnequipCommandProcessor.cs -> UnequipAsync(player, args.ToLower()); the
    # game's UnequipItem takes "all" or an equipped item.
    if not words:
        raise CommandRefused("Use !unequip <item> or !unequip all")
    if len(words) == 1 and words[0].lower() == "all":
        return GameCommand("unequip", "all")
    return GameCommand("unequip", resolve_item(words).name.lower())


# !toggle's words and the identifier each sends (ToggleCommandProcessor.cs).
# RavenBot matches them anywhere in the arguments; here only one exact word counts.
TOGGLE_WORDS = {
    "helm": "toggle_helmet",
    "helmet": "toggle_helmet",
    "cape": "toggle_cape",
    "cloak": "toggle_cape",
    "pet": "toggle_pet",
}


def _toggle(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    if len(words) != 1 or words[0].lower() not in TOGGLE_WORDS:
        raise CommandRefused("Use !toggle helmet, !toggle cape or !toggle pet")
    return GameCommand(TOGGLE_WORDS[words[0].lower()], {})


def _diaper(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # DiaperModeProcessor.cs ignores arguments; the game takes off all armour,
    # and toggling again equips the best items.
    return GameCommand("toggle_diaper_mode", {})


# ---------------------------------------------------------------------------
# Movement
# ---------------------------------------------------------------------------

def _teleport(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # TeleportProcessor.cs -> TeleportAsync(player, cmd.Arguments); the game's
    # TeleportToIsland.cs needs a Teleportation Tome for one of the islands.
    if not words:
        raise CommandRefused("Which island?")
    island = words[0].lower()
    if island not in TELEPORT_ISLANDS or len(words) > 1:
        raise CommandRefused(f"'{words[0]}' is not an island you can teleport to")
    return GameCommand("teleport_island", island)


def _travel(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # TravelCommandProcessor.cs -> TravelAsync(player, destination.ToLower()).
    if not words:
        raise CommandRefused("Which island?")
    island = words[0].lower()
    if island not in SAILABLE_ISLANDS or len(words) > 1:
        raise CommandRefused(f"'{words[0]}' is not an island the ferry sails to")
    return GameCommand("ferry_travel", island)


def _sail(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # SailCommandProcessor.cs: the disembark alias always leaves the ferry;
    # bare !sail boards it; "stop" leaves; an island travels there. A player
    # name as the destination needs streamer/mod flags in the game, so it is
    # refused here rather than passed on.
    if name == "disembark":
        return GameCommand("ferry_leave", {})
    if not words:
        return GameCommand("ferry_enter", {})
    form = words[0].lower()
    if form == "stop":
        return GameCommand("ferry_leave", {})
    if len(words) == 1 and form in SAILABLE_ISLANDS:
        return GameCommand("ferry_travel", form)
    raise CommandRefused(f"'{words[0]}' is not an island the ferry sails to")


def _ferry(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # FerryCommandProcessor.cs: an argument starting with "boost" uses a Ferry
    # Boost Scroll, anything else asks for the ferry's status. We take the
    # bare command, the exact word "boost" and "info" only.
    if not words:
        return GameCommand("ferry_info", {})
    form = words[0].lower()
    if form == "boost":
        return GameCommand("ferry_boost", {})
    if form == "info":
        return GameCommand("ferry_info", {})
    raise CommandRefused(f"'{words[0]}' is not a !{name} subcommand")


# ---------------------------------------------------------------------------
# Tavern games
# ---------------------------------------------------------------------------

def _tictactoe(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # TicTacToeCommandProcessor.cs: bare activates, "reset" resets, a square
    # number plays; anything else is not sent.
    if not words:
        return GameCommand("ttt_activate", {})
    if len(words) == 1 and words[0].lower() == "reset":
        return GameCommand("ttt_reset", {})
    if len(words) == 1 and words[0].isdigit():
        square = parse_count(words[0], 9, "square")
        return GameCommand("ttt_play", square)
    raise CommandRefused("A square from 1 to 9, or reset")


def _racing(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # RacingCommandProcessor.cs: bare races the equipped pet, "reset" starts
    # the race over; anything else is not sent.
    if not words:
        return GameCommand("pet_race_play", {})
    if len(words) == 1 and words[0].lower() == "reset":
        return GameCommand("pet_race_reset", {})
    raise CommandRefused(f"'{words[0]}' is not a !{name} subcommand")


# ---------------------------------------------------------------------------
# Quests, the tower, hero mode, Ravebridge
# ---------------------------------------------------------------------------

def _quest(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # QuestCommandProcessor.cs -> QuestAsync(player, cmd.Arguments ?? "").
    # The game's QuestChat parses the subcommands itself (accept, deliver,
    # chains, begin, answer, abandon, title, achievements, list, village, give,
    # vote, stream); a deliberate pass-through, limited to plain words.
    # QuestChat.HandleAsync (Ravenfall-Legacy QuestCommand.cs) also routes a
    # first word of ravebridge/rb, hero, title(s) and achievement(s)/ach to
    # those commands, so those go through the same rules as !ravebridge,
    # !hero, !title and !achievements instead of around them.
    if words:
        first, rest = words[0].lower(), words[1:]
        if first in ("ravebridge", "rb"):
            return _ravebridge(first, rest, ctx)
        if first == "hero":
            return _hero(first, rest, ctx)
        if first in ("title", "titles"):
            return _title(first, rest, ctx)
        if first in ("achievements", "achievement", "ach"):
            return _achievements(first, rest, ctx)
    return GameCommand("quest_command", check_query(words) if words else "")


def _title(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # TitleCommandProcessor.cs -> QuestAsync with "title " + arguments; bare
    # lists the earned titles, a number or off wears one.
    _refuse_form(name, "" if not words else "<arg>", TITLE_FORMS)
    return GameCommand("quest_command", f"title {check_query(words)}" if words else "title")


def _achievements(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # AchievementsCommandProcessor.cs sends "achievements" whatever the arguments.
    return GameCommand("quest_command", "achievements")


def _ravebridge(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # RavebridgeCommandProcessor.cs -> QuestAsync with "ravebridge " + arguments.
    form = words[0].lower() if words else ""
    _refuse_form(name, form, RAVEBRIDGE_FORMS)
    return GameCommand("quest_command", f"ravebridge {form}" if form else "ravebridge")


def _hero(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # HeroCommandProcessor.cs -> QuestAsync with "hero " + arguments.
    form = words[0].lower() if words else ""
    _refuse_form(name, form, HERO_FORMS)
    return GameCommand("quest_command", f"hero {form}" if form else "hero")


def _tower(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # TowerCommandProcessor.cs -> TowerAsync(player, args.Trim()); the game's
    # TowerCommand parses everything itself (leave, boss, climb, part, floor,
    # town, rest, talk, map, info, records, rush, wait, "1-3"...). Policy:
    # everything except closing the tower, moving the whole group (all, and a
    # boss rush but for "rush info") and "auto".
    # TowerCommand.cs drops a leading "vote " before reading the action
    # ("!tower vote climb" is "!tower climb"), so check the word after it too.
    action_words = words[1:] if words and words[0].lower() == "vote" else words
    if action_words and action_words[0].lower() in TOWER_DENIED_FIRST_WORDS:
        raise CommandRefused(f"!tower {action_words[0].lower()} is not allowed")
    if action_words and action_words[0].lower() in TOWER_RUSH_WORDS and not (
        len(action_words) == 2 and action_words[1].lower() in TOWER_RUSH_ALLOWED
    ):
        raise CommandRefused(f"!tower {action_words[0].lower()} is not allowed (!tower rush info is)")
    return GameCommand("tower_command", check_query(words) if words else "")


def _shop(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # ShopCommandProcessor.cs -> ShopAsync(player, cmd.Arguments ?? ""): bare
    # (or "list") shows the streamer's tavern shelves; the streamer's admin
    # forms (remove, price, report) are denied.
    form = words[0].lower() if words else ""
    _refuse_form(name, form, SHOP_FORMS)
    return GameCommand("shop_command", form)


def _decor(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # DecorCommandProcessor.cs -> DecorAsync(player, cmd.Arguments ?? ""); the
    # game's DecorCommand takes "gift/give/price <piece>" only.
    if not words:
        return GameCommand("decor_command", "")
    form = words[0].lower()
    if form not in ("gift", "give", "price"):
        raise CommandRefused(f"'{words[0]}' is not a !{name} subcommand")
    if len(words) < 2:
        raise CommandRefused("Name a decor piece")
    return GameCommand("decor_command", check_query(words))


def _boat(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # BoatCommandProcessor.cs -> BoatAsync(player, cmd.Arguments ?? ""); the
    # game's BoatCommand parses build/buy, look/looks, the look slots, and the
    # guest forms invite/join/accept/decline/leave, plus bare and list.
    form = words[0].lower() if words else ""
    if form in ("invite", "join") and len(words) > 1:
        player_name(words[1])
    _refuse_form(name, form, BOAT_FORMS)
    return GameCommand("boat_command", check_query(words) if words else "")


# ---------------------------------------------------------------------------
# Skill trees, gems, pets
# ---------------------------------------------------------------------------

def _skill_tree(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # SkillTreeCommandProcessor.cs -> SkillTreeAsync(player, arguments); the
    # game's SkillsCommand takes a tree's or a skill's name, or nothing.
    return GameCommand("skills_command", check_query(words) if words else "")


def _learn(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # SkillTreeCommandProcessor.cs (Learn) prepends "learn".
    return GameCommand("skills_command", f"learn {check_query(words)}" if words else "learn")


def _loadout(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # SkillTreeCommandProcessor.cs (Loadout) prepends "loadout"; bare shows
    # the loadout, arguments fill or clear a slot.
    _refuse_form(name, "" if not words else "<args>", LOADOUT_FORMS)
    return GameCommand("skills_command", f"loadout {check_query(words)}" if words else "loadout")


def _respec(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # SkillTreeCommandProcessor.cs (Respec) prepends "respec"; adding
    # "confirm" spends the points back.
    return GameCommand("skills_command", f"respec {check_query(words)}" if words else "respec")


def _gems(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # GemsCommandProcessor.cs -> GemsAsync(player, arguments); the game's
    # GemsCommand parses "enchant <gem> [n]", "combine/merge <gem> <tier> [n]"
    # or a gem's name. A deliberate pass-through.
    return GameCommand("gems_command", check_query(words) if words else "")


def _socket(action: str):
    # GemsCommandProcessor.cs (Socket/Unsocket) prepend their action; the game
    # takes "<item> [gem tier] [socket]" and asks "confirm" to risk a gem.
    def handler(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
        return GameCommand("gems_command", f"{action} {check_query(words)}" if words else action)
    return handler


def _pets(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # PetsCommandProcessor.cs -> PetsAsync(player, args.Trim()); the game's
    # PetCommand parses starter, stable, use/away, rename, skills, slot,
    # evolve, wake, hatch, release and about. All allowed, including release.
    return GameCommand("pet_command", check_query(words) if words else "")


def _tame(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
    # TameCommandProcessor.cs -> TameAsync(player, args.Trim()); the game's
    # TameCommand takes a kind of creature or "stop".
    return GameCommand("tame_command", check_query(words) if words else "")


# ---------------------------------------------------------------------------
# The banana island (one packet, the command first: MangroveCommandProcessor.cs)
# ---------------------------------------------------------------------------

def _mangrove(command: str):
    # MangroveCommandProcessor.cs -> MangroveAsync(player, "<command> <args>").
    def handler(name: str, words: list[str], ctx: TranslateContext) -> GameCommand:
        return GameCommand("mangrove_command", f"{command} {check_query(words)}".rstrip() if words else command)
    return handler
