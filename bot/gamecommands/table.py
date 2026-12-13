"""The allowlist: one entry per RavenBot command, from the registration list in
LocalBot.Shared/DefaultTextCommandHandler.cs, plus ROBot's !snowball (towns
run LocalBot, which has none; it is a shorthand for !use snowball <name>).

Flipping a command means changing its `state` here (or a form's state in the
`*_FORMS` dict in `bot/gamecommands/handlers.py`, which the mixed commands
share). `DENIED` is the streamer's decision; `UNDECIDED` is denied for now and
waiting for one.

Identifiers are what RavenBot sends through
RavenBot.Core.Ravenfall/RavenfallApi.cs; "chat only" commands never reach the
game and are refused. The debug-only !drop and !add are registered behind
`#if DEBUG` in RavenBot and listed here as denied so they can never be flipped
on by accident.
"""

from __future__ import annotations

from bot.gamecommands import handlers as h
from bot.gamecommands.base import ALLOWED, DENIED, UNDECIDED, CommandSpec

SPECS: list[CommandSpec] = [
    # -- game and moderation control, all denied --------------------------------
    CommandSpec(("ravenfall",), DENIED, "reload", note="reload/update restart or update the game; help is a chat reply"),
    CommandSpec(("drop",), DENIED, "item_drop_event", note="debug builds only; starts an item drop event"),
    CommandSpec(("add",), DENIED, "join", note="debug builds only; force-adds a player"),
    CommandSpec(("join",), DENIED, "join", note="chatters must join as themselves, not through the streamer's character"),
    CommandSpec(("leave",), DENIED, "leave"),
    CommandSpec(("clan",), DENIED, "clan_info", note="all forms: info, stats, rank, join, leave, invite, accept, decline, promote, demote, remove"),
    CommandSpec(("auto",), DENIED, "autojoin_limit", note="all forms: dungeon, raid, tower, rest, join, limit, use, stop, status"),
    CommandSpec(("village", "town"), DENIED, "get_village_boost", note="res/resources read, but a skill name sets every hut; the whole command denied"),
    CommandSpec(("raidwar",), DENIED, "raid_streamer", note="raids another stream's players"),
    CommandSpec(("pirates", "pirate"), DENIED, "mangrove_command", note="calls the pirates' raid on the banana island"),
    CommandSpec(("rpg",), DENIED, "join", note="old catch-all: join/task/update"),
    CommandSpec(("sell", "buy"), DENIED, "sell_item", note="marketplace trading"),
    CommandSpec(("vendor",), DENIED, "vendor_item", note="selling to the vendor"),
    CommandSpec(("market",), DENIED, "marketplace"),
    CommandSpec(("kick",), DENIED, "kick"),
    CommandSpec(("unstuck", "stuck"), DENIED, "unstuck", note="with a target or all/training it moves other players"),
    CommandSpec(("monster",), DENIED, "monster"),
    CommandSpec(("day",), DENIED, "set_time"),
    CommandSpec(("night",), DENIED, "set_time"),
    CommandSpec(("explimit",), DENIED, "exp_multiplier_limit"),
    CommandSpec(("noitemreq",), DENIED, "toggle_item_requirements"),
    CommandSpec(("upload",), DENIED, "upload_state", note="uploads the game's log or state to the server"),
    CommandSpec(("help",), DENIED, None, note="chat reply only, nothing reaches the game"),
    CommandSpec(("pubsub", "channelpointrewards"), DENIED, None, note="chat reply only"),

    CommandSpec(("appearance",), DENIED, "change_appearance", note="overwrites the character's look permanently"),

    # -- gear and looks ---------------------------------------------------------
    CommandSpec(("unequip",), ALLOWED, "unequip", handler=h._unequip, note="an item or all; !equip undoes it"),
    CommandSpec(("toggle",), ALLOWED, "toggle_helmet", handler=h._toggle, note="helmet/cape/pet visibility, one exact word"),
    CommandSpec(("diaper",), ALLOWED, "toggle_diaper_mode", handler=h._diaper, note="armour off; again re-equips the best items"),
    CommandSpec(("equip",), ALLOWED, "equip", handler=h._equip, note="an item, all, a role, daggers (v0.9.8.4a), or offhand <one-handed sword, axe or dagger> (v0.9.8)"),
    CommandSpec(("outfit", "outfits"), ALLOWED, "outfit_command", handler=h._outfit, note="all forms: bare, save, pin, auto, a skill"),
    CommandSpec(("skin", "skins"), ALLOWED, "skin_command", handler=h._skin, note="looks (v0.9.8.4a): bare lists, a look puts it on (as !equip does), off <slot> takes it off"),
    CommandSpec(("pet",), ALLOWED, "get_pet", handler=h._pet, note="bare shows the cosmetic pet, an argument sets it; battle pets are !pets"),
    CommandSpec(("claim", "redeem"), ALLOWED, "redeem_tokens", handler=h._redeem, note="spends seasonal tokens and tavern-shelf coins"),

    # -- mixed: some forms allowed, some denied ---------------------------------
    CommandSpec(("show",), ALLOWED, "observe", forms=h.SHOW_FORMS, handler=h._show, note="bare points the camera at the character; a target is moderator-only and denied"),
    CommandSpec(("small",), ALLOWED, "set_player_scale", forms=h.SMALL_FORMS, handler=h._small, note="bare shrinks the character; a target shrinks another player"),
    CommandSpec(("big",), ALLOWED, "set_player_scale", forms=h.BIG_FORMS, handler=h._big, note="bare grows the character; a target is streamer/mod only"),
    CommandSpec(("arena",), ALLOWED, "arena_join", forms=h.ARENA_FORMS, handler=h._arena, note="join/leave allowed; start/end/cancel/kick/add are the streamer's"),
    CommandSpec(("dungeon",), ALLOWED, "dungeon_join", forms=h.DUNGEON_FORMS, handler=h._dungeon, note="bare joins once; skill get/set/clear allowed; the rest is streamer control"),
    CommandSpec(("raid",), ALLOWED, "raid_join", forms=h.RAID_FORMS, handler=h._raid, note="bare joins once; skill get/set/clear allowed; streamer raids denied"),
    CommandSpec(("weather",), ALLOWED, "set_weather", forms=h.WEATHER_FORMS, handler=h._weather, note="bare tells the weather; changing it is streamer-only"),
    CommandSpec(("title", "titles"), ALLOWED, "quest_command", forms=h.TITLE_FORMS, handler=h._title, note="bare lists the titles; a number or off wears one"),
    CommandSpec(("loadout",), ALLOWED, "skills_command", forms=h.LOADOUT_FORMS, handler=h._loadout, note="bare shows the loadout; arguments fill or clear a slot"),
    CommandSpec(("hero",), ALLOWED, "quest_command", forms=h.HERO_FORMS, handler=h._hero, note="join/heal/taunt/cheer/revive/boon votes/elite allowed; start/end are the streamer's"),
    CommandSpec(("ravebridge", "rb"), ALLOWED, "quest_command", forms=h.RAVEBRIDGE_FORMS, handler=h._ravebridge, note="join/leave/follow/stop/heal/revive/status/end allowed; start denied"),
    CommandSpec(("shop", "shelves"), ALLOWED, "shop_command", forms=h.SHOP_FORMS, handler=h._shop, note="bare and list show the shelves; remove/price/report are the streamer's"),
    CommandSpec(("boat",), ALLOWED, "boat_command", forms=h.BOAT_FORMS, handler=h._boat, note="all forms: build, looks, guest forms, list, bare"),
    CommandSpec(("tower",), ALLOWED, "tower_command", handler=h._tower, note="everything except close/all/auto and a boss rush (rush info is allowed); a deliberate pass-through the game parses itself"),

    # -- !exp: both RavenBot registrations send different identifiers; the live
    #    one is exp_multiplier, the policy wants the exp scrolls ---------------
    CommandSpec(("exp",), ALLOWED, "use_exp_scroll", handler=h._exp, note="uses exp scrolls (RavenBot's second !exp registration wins live as exp_multiplier; deliberately not chosen)"),

    # -- movement ---------------------------------------------------------------
    CommandSpec(("train", "task"), ALLOWED, "task", handler=h._train),
    CommandSpec(("sail", "disembark"), ALLOWED, "ferry_enter", handler=h._sail),
    CommandSpec(("travel",), ALLOWED, "ferry_travel", handler=h._travel),
    CommandSpec(("ferry",), ALLOWED, "ferry_info", handler=h._ferry),
    CommandSpec(("onsen", "rest"), ALLOWED, "onsen_join", handler=h._onsen),
    CommandSpec(("teleport",), ALLOWED, "teleport_island", handler=h._teleport),

    # -- affecting others -------------------------------------------------------
    CommandSpec(("duel",), ALLOWED, "duel", handler=h._duel),

    # -- crafting and gathering -------------------------------------------------
    CommandSpec(("craft",), ALLOWED, "craft", handler=h._produce("craft")),
    CommandSpec(("brew", "conjure", "alchemise", "alchemize"), ALLOWED, "brew", handler=h._produce("brew")),
    CommandSpec(("cook", "prepare"), ALLOWED, "cook", handler=h._produce("cook")),
    CommandSpec(("gather",), ALLOWED, "gather", handler=h._skill_target("gather")),
    CommandSpec(("mine",), ALLOWED, "mine", handler=h._skill_target("mine")),
    CommandSpec(("farm",), ALLOWED, "farm", handler=h._skill_target("farm")),
    CommandSpec(("chop",), ALLOWED, "chop", handler=h._skill_target("chop")),
    CommandSpec(("fish",), ALLOWED, "fish", handler=h._skill_target("fish")),

    # -- items ------------------------------------------------------------------
    CommandSpec(("gift",), ALLOWED, "gift_item", handler=h._gift, note="only to the streamer's other characters; item sets refused for now"),
    CommandSpec(("send", "transfer"), ALLOWED, "send_item", handler=h._send, note="only to the streamer's own characters"),
    CommandSpec(("use", "consume", "eat", "drink"), ALLOWED, "use_item", handler=h._use),
    CommandSpec(("snowball",), ALLOWED, "use_item", handler=h._snowball, note="ROBot only (LocalBot has no !snowball); the same as !use snowball <name>"),
    CommandSpec(("enchant",), ALLOWED, "enchant", handler=h._enchant, note="all forms: cooldown, clear cooldown, remove, replace, req"),
    CommandSpec(("disenchant",), ALLOWED, "disenchant", handler=h._disenchant),
    CommandSpec(("value",), ALLOWED, "value_item", handler=h._value),
    CommandSpec(("req", "requirement"), ALLOWED, "req_item", handler=h._requirement),
    CommandSpec(("count", "items"), ALLOWED, "get_item_count", handler=h._count),
    CommandSpec(("usage", "uses"), ALLOWED, "item_usage", handler=h._usage),
    CommandSpec(("examine",), ALLOWED, "examine_item", handler=h._examine),

    # -- tavern games -----------------------------------------------------------
    CommandSpec(("tictactoe", "ttt"), ALLOWED, "ttt_activate", handler=h._tictactoe),
    CommandSpec(("race", "racing"), ALLOWED, "pet_race_play", handler=h._racing),
    CommandSpec(("dig",), ALLOWED, "mangrove_command", handler=h._mangrove("dig")),
    CommandSpec(("banana", "bananas"), ALLOWED, "mangrove_command", handler=h._mangrove("banana")),
    CommandSpec(("regatta",), ALLOWED, "mangrove_command", handler=h._mangrove("regatta")),

    # -- quests -----------------------------------------------------------------
    CommandSpec(("quest", "quests"), ALLOWED, "quest_command", handler=h._quest, note="the game parses the subcommands itself; a deliberate pass-through"),
    CommandSpec(("achievements", "achievement"), ALLOWED, "quest_command", handler=h._achievements),
    CommandSpec(("decor",), ALLOWED, "decor_command", handler=h._decor),

    # -- skill trees, gems, pets ------------------------------------------------
    CommandSpec(("tree", "skilltree", "talents"), ALLOWED, "skills_command", handler=h._skill_tree),
    CommandSpec(("learn",), ALLOWED, "skills_command", handler=h._learn),
    CommandSpec(("respec",), ALLOWED, "skills_command", handler=h._respec),
    CommandSpec(("gems", "gem"), ALLOWED, "gems_command", handler=h._gems),
    CommandSpec(("socket",), ALLOWED, "gems_command", handler=h._socket("socket")),
    CommandSpec(("unsocket",), ALLOWED, "gems_command", handler=h._socket("unsocket")),
    CommandSpec(("pets", "battlepet"), ALLOWED, "pet_command", handler=h._pets, note="all forms, including release"),
    CommandSpec(("tame",), ALLOWED, "tame_command", handler=h._tame),

    # -- read-only info ---------------------------------------------------------
    CommandSpec(("stats", "skills"), ALLOWED, "player_stats", handler=h._stats),
    CommandSpec(("eq", "equipment"), ALLOWED, "player_eq", handler=h._equipment),
    CommandSpec(("coins", "gold", "res", "resources", "resource"), ALLOWED, "player_resources", handler=h._resources),
    CommandSpec(("townres", "townresources"), ALLOWED, "town_resources", handler=h._town_resources),
    CommandSpec(("highest", "top"), ALLOWED, "highest_skill", handler=h._highest),
    CommandSpec(("leaderboard", "highscore", "hs"), ALLOWED, "highscore", handler=h._highscore),
    CommandSpec(("where", "island"), ALLOWED, "island_info", handler=h._island_info),
    CommandSpec(("training",), ALLOWED, "train_info", handler=h._training_info),
    CommandSpec(("loot",), ALLOWED, "get_loot", handler=h._loot),
    CommandSpec(("inspect",), ALLOWED, "inspect", handler=h._inspect, note="a player name is sent as that player (GameCommand.sender_name), like RavenBot"),
    CommandSpec(("scrolls",), ALLOWED, "scrolls_count", handler=h._scrolls),
    CommandSpec(("status", "effects"), ALLOWED, "get_status_effects", handler=h._status),
    CommandSpec(("online",), ALLOWED, "player_count", handler=h._online),
    CommandSpec(("multiplier",), ALLOWED, "multiplier", handler=h._multiplier),
    CommandSpec(("rested",), ALLOWED, "rested_status", handler=h._rested),
    CommandSpec(("version",), ALLOWED, "client_version", handler=h._version),
    CommandSpec(("villagers", "huts"), ALLOWED, "villagers", handler=h._villagers),
    CommandSpec(("dps", "damage", "dmg"), ALLOWED, "dps", handler=h._dps),
    CommandSpec(("token", "tokens"), ALLOWED, "token_count", handler=h._tokens),
]
