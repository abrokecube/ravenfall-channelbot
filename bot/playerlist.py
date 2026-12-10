"""The `!playerlist` paste: a fixed-width text report of the players in a town.

`render_player_list` builds it from what the command fetched (the `players`,
`multiplier`, `village` and `tower` queries and each player's EXP rate from
Prometheus), so it runs without a game.

By default DPS and clan (from v0.9.8.3a) show only when some player has
something in them, so the list looks as before on older games and stays narrow
when nobody is fighting. Pet and title show only when sorting by them. The
`columns` argument replaces all of that with the columns asked for, in order.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Sequence

import ravenpy
from ravenpy import Islands, Skills

from utils import utils
from utils.format_time import TimeSize, format_seconds

from . import braille
from .ravenfall import Character

# [timestamp, exp per second] pairs, oldest first.
ExpSeries = Sequence[Sequence[float]]

SORT_CHOICES: Dict[str, List[str]] = {
    'name': ['n', 'username'],
    'combatlevel': ['cl', 'combat', 'level', 'lv'],
    'exprate': ['exp', 'xp', 'xprate', 'exph', 'rate'],
    'coins': ['coin', 'money', 'gold'],
    'resttime': ['rest', 'rested', 'rt'],
    'island': ['isl', 'location'],
    'training': ['skill', 'train'],
    'status': ['activity', 'where'],
    'dps': ['hps'],
    'damage': ['dmg', 'totaldamage'],
    'kills': ['kill'],
    'clan': [],
    'pet': ['pets'],
    'none': [],
}
GROUP_CHOICES: List[str] = ['training', 'island', 'clan', 'none']

TRAINING_GROUPS = [
    "Attack", "Defense", "Strength", "Health", "Magic", "Ranged", "Woodcutting", "Fishing",
    "Mining", "Crafting", "Cooking", "Farming", "Slayer", "Sailing", "Healing", "Gathering",
    "Alchemy", "Taming",
]
ISLAND_GROUPS = [
    "Home", "Away", "Ironhill", "Kyo", "Heim", "Atria", "Eldara", "Mangrove", "Ravebridge",
    "Sea", "War", "Tower", "Sailing", "Tower town",
]
EVENT_ISLANDS = (Islands.Mangrove, Islands.Ravebridge, Islands.War, Islands.Tower)

GRAPH_WIDTH = 26


# --- [ one player ] ---------------------------------------------------------

def tower_place(c: Character) -> str:
    """Where in the tower: `tower town`, `tower 2-4`, `tower F2`, or `tower` on games
    that don't say."""
    if c.in_tower_town:
        return "tower town"
    if c.tower_floor and c.tower_part:
        return f"tower {c.tower_floor}-{c.tower_part}"
    if c.tower_floor:
        return f"tower F{c.tower_floor}"
    return "tower"


def status_text(c: Character) -> str:
    # Later checks win, as in !character.
    where = ""
    if c.in_raid:
        where = "raid"
    if c.in_arena:
        where = "arena"
    if c.in_duel:
        where = "duel"
    if c.in_ravebridge:
        where = "Ravebridge"
    if c.in_dungeon:
        where = "dungeon"
    if c.in_tower:
        where = tower_place(c)
    if c.in_onsen:
        where = "resting"
    return where


def status_rank(c: Character) -> int:
    # The precedence of status_text, most important first.
    flags = (c.in_onsen, c.in_tower, c.in_dungeon, c.in_ravebridge, c.in_duel, c.in_arena, c.in_raid)
    for rank, flag in enumerate(flags):
        if flag:
            return rank
    return len(flags)


def island_text(c: Character) -> str:
    if c.island == Islands.Sea:
        return "Sea"
    if c.island:
        return c.island.name.capitalize()
    if c.is_sailing:
        return "Sailing"
    return ""


def island_group(c: Character) -> str:
    if c.in_tower_town:
        return "Tower town"
    if c.in_tower and c.tower_floor:
        return f"Tower floor {c.tower_floor}"
    if c.in_tower:
        return "In the tower"
    if c.island == Islands.Sea:
        return "Sea"
    if c.island:
        return c.island.name
    if c.is_sailing:
        return "Sailing"
    return "Unknown"


def exp_rate(series: ExpSeries | None) -> float:
    return float(series[-1][1]) if series else 0.0


def training_text(c: Character) -> str:
    stats = []
    for stat in c.training_stats:
        enchant = f"[+{stat.enchant_levels}]" if stat.enchant_levels > 0 else ""
        stats.append(utils.strjoin(
            " ",
            f"{stat.skill.name} {stat.level}",
            enchant,
            f"({stat.level_exp / stat.total_exp_for_level:.1%})",
        ))
    return ", ".join(stats)


def rested_text(c: Character) -> str:
    seconds = c.rested_time.total_seconds()
    if seconds <= 0:
        return "0s"
    # + while resting fills it, - while it runs down.
    return format_seconds(seconds, TimeSize.SMALL, 2) + ("+" if c.in_onsen else "-")


def combat_rate(c: Character) -> float:
    return max(c.dps, c.hps)


def dps_text(c: Character) -> str:
    if c.hps > c.dps:
        return f"{c.hps:,.0f} HPS"
    if c.dps > 0:
        return f"{c.dps:,.0f}"
    return ""


def pet_text(c: Character) -> str:
    if not (c.pet_species or c.pet_name):
        return ""
    kind = utils.strjoin(" ", c.pet_species, f"Lv{c.pet_level}" if c.pet_level else "")
    if c.pet_name and c.pet_name != c.pet_species:
        return f"{c.pet_name} ({kind})" if kind else c.pet_name
    return kind


def graph_text(series: ExpSeries | None) -> str:
    if not series:
        return " " * GRAPH_WIDTH
    return braille.simple_line_graph(
        series, max_gap=30, width=GRAPH_WIDTH, fill_type=1, hard_min_val=1, monospace=True
    )


def notes_for(c: Character, series: ExpSeries | None) -> str:
    """What the player should do: sail to a better island, or why they earn nothing."""
    is_event_island = c.island in EVENT_ISLANDS or c.in_ravebridge
    skill_at_999 = False
    skill_maxed = False
    if c.training:
        if c.training in (Skills.All, Skills.Health):
            t_skill = min(c.attack, c.defense, c.strength, key=lambda x: x.level)
        else:
            t_skill = c.get_skill(c.training)
        skill_at_999 = t_skill.level >= 999
        skill_maxed = skill_at_999 and (t_skill.level_exp / t_skill.total_exp_for_level) > 0.99

    sail_to = ""
    sailing_and_fishing = c.is_sailing and c.training == Skills.Fishing
    if (c.training and c.training != Skills.Sailing and not is_event_island
            and not c.in_duel and not sailing_and_fishing
            # The tower pays the island's rate, so there is no island to advise.
            and not (c.in_raid or c.in_dungeon or c.in_tower)):
        if c.training in (Skills.All, Skills.Health):
            skill = max(c.attack, c.defense, c.strength, key=lambda x: x.level)
        else:
            skill = c.get_skill(c.training)
        rec_min = ravenpy.get_island_for_level(skill.level)
        rec_max = rec_min
        if skill.skill in ravenpy.fighting_skills and skill.level < c.combat_level:
            rec_max = max(ravenpy.get_island_for_level(c.combat_level), rec_min, key=lambda x: x.value)
        wrong_island = (not c.island or c.island.value > rec_max.value) or c.island.value < rec_min.value
        if not skill_at_999 and wrong_island:
            # A combat skill is sent to its own level's island, never up to
            # the combat level's, though anywhere in between is left alone.
            sail_to = f"Sail to {rec_min.name.capitalize()}"

    not_earning = ""
    # No series at all says nothing: Prometheus may not have the player yet.
    if (series and not c.is_resting and not c.is_sailing and not is_event_island
            and not skill_maxed and not any(v != 0 for _, v in list(series)[-15:])):
        not_earning = "Not earning exp"

    return utils.strjoin(", ", "Skill maxed" if skill_maxed else "", not_earning, sail_to)


# --- [ the list ] -----------------------------------------------------------

def sort_players(players: Sequence[Character], sort_by: str,
                 exp_series: Mapping[str, ExpSeries]) -> List[Character]:
    def name(c: Character) -> str:
        return c.user_name.lower()

    def training_key(c: Character):
        if not c.training:
            return (1, "", 0)
        top_level = max((s.level for s in c.training_stats), default=0)
        return (0, c.training.name, -top_level)

    def island_key(c: Character):
        if c.island:
            return (0, c.island.value, 0)
        if c.is_sailing:
            return (1, 0, 0)
        if c.in_tower:
            return (2, 0 if c.in_tower_town else 1, c.tower_floor)
        return (3, 0, 0)

    keys: Dict[str, Callable[[Character], Any]] = {
        'name': lambda c: name(c),
        'combatlevel': lambda c: (-c.combat_level, name(c)),
        'exprate': lambda c: (-exp_rate(exp_series.get(c.id)), name(c)),
        'coins': lambda c: (-c.coins, name(c)),
        'resttime': lambda c: (-c.rested_time.total_seconds(), name(c)),
        'island': lambda c: (island_key(c), name(c)),
        'training': lambda c: (training_key(c), name(c)),
        'status': lambda c: (status_rank(c), c.tower_floor, name(c)),
        'dps': lambda c: (-combat_rate(c), name(c)),
        'damage': lambda c: (-c.total_damage, name(c)),
        'kills': lambda c: (-c.kills, name(c)),
        'clan': lambda c: (not c.clan, c.clan.lower(), name(c)),
        'pet': lambda c: (not (c.pet_species or c.pet_name), -c.pet_level, c.pet_species.lower(), name(c)),
    }
    key = keys.get(sort_by)
    return sorted(players, key=key) if key else list(players)


def group_players(players: Sequence[Character], group_by: str) -> Dict[str, List[Character]]:
    """Players by group name, in the order the groups are shown. Empty groups are left out."""
    groups: Dict[str, List[Character]] = defaultdict(list)
    match group_by:
        case "training":
            for p in players:
                groups[p.training.name if p.training else "Not training"].append(p)
            # Skills with no place in the list come after the others, before "Not training".
            def training_order(g: str):
                if g == "Not training":
                    return (len(TRAINING_GROUPS) + 1, g)
                return (TRAINING_GROUPS.index(g) if g in TRAINING_GROUPS else len(TRAINING_GROUPS), g)

            return _ordered(groups, training_order)
        case "island":
            for p in players:
                groups[island_group(p)].append(p)

            def island_order(g: str):
                if g in ISLAND_GROUPS:
                    return (0, ISLAND_GROUPS.index(g), 0)
                if g.startswith("Tower floor "):
                    return (1, 0, int(g.rsplit(" ", 1)[1]))
                tail = ["In the tower", "Unknown"]
                return (2, tail.index(g) if g in tail else -1, 0)

            return _ordered(groups, island_order)
        case "clan":
            for p in players:
                groups[p.clan or "No clan"].append(p)
            return _ordered(groups, lambda g: (g == "No clan", g.lower()))
        case _:
            return {"": list(players)} if players else {}


def _ordered(groups: Dict[str, List[Character]], key: Callable[[str], Any]) -> Dict[str, List[Character]]:
    return {g: groups[g] for g in sorted(groups, key=key) if groups[g]}


def tower_summary(tower: Mapping[str, Any] | None) -> str:
    """`floor 2, part 4 (fight, boss 45%) · 5 on floors · 3 in town`, or "" when no
    climb is going on."""
    if not isinstance(tower, Mapping):
        return ""
    phase = str(tower.get('phase') or "")
    on_floors = int(tower.get('playersonfloors') or 0)
    in_town = int(tower.get('playersintown') or 0)
    if phase in ("", "Closed") and not on_floors and not in_town:
        return ""

    floor, part = int(tower.get('floor') or 0), int(tower.get('part') or 0)
    if floor and part:
        place = f"floor {floor}, part {part}"
    elif floor:
        place = f"floor {floor}"
    elif tower.get('allcleared'):
        place = "all floors cleared"
    else:
        place = ""

    details = [phase.lower()] if phase else []
    boss = tower.get('boss') if isinstance(tower.get('boss'), Mapping) else {}
    if phase == "Fight" and boss.get('maxhealth'):
        details.append(f"boss {float(boss.get('healthpercent') or 0):.0%}")
    seconds_left = float(tower.get('secondsleft') or 0)
    if phase in ("Countdown", "Fight") and seconds_left > 0:
        details.append(f"{format_seconds(seconds_left, TimeSize.SMALL, 2)} left")
    if details:
        place = f"{place} ({', '.join(details)})" if place else ", ".join(details)

    return " · ".join(x for x in (
        place,
        f"{on_floors} on floors" if on_floors else "",
        f"{in_town} in town" if in_town else "",
    ) if x)


def multiplier_text(multiplier: Mapping[str, Any]) -> str:
    mult = int(multiplier.get('multiplier') or 1)
    if mult <= 1:
        return f"{mult}x"
    return (
        f"{mult}x, ends in {format_seconds(multiplier.get('timeleft') or 0, TimeSize.LONG)}, "
        f"event: {multiplier.get('eventname') or 'none'}"
    )


def action_symbol(notes: str) -> str:
    """The first column: x not earning, * should sail, - skill maxed."""
    if "Not earning exp" in notes:
        return "x"
    if "Sail to" in notes:
        return "*"
    if "Skill maxed" in notes:
        return "-"
    return " "


# (header, right aligned, minimum width, cell)
Column = tuple[str, bool, int, Callable[[Character], str]]

# The columns `columns=` can pick, by name, with their aliases. USER NAME is always first.
COLUMN_CHOICES: Dict[str, List[str]] = {
    'level': ['cl', 'combatlevel', 'combat', 'lv'],
    'status': ['activity', 'where'],
    'island': ['isl', 'location'],
    'rest': ['resttime', 'rested', 'rt'],
    'coins': ['coin', 'money', 'gold'],
    'dps': ['hps'],
    'clan': [],
    'pet': ['pets'],
    'title': ['titles'],
    'exprate': ['exp', 'xp', 'xprate', 'rate'],
    'graph': ['chart'],
    'training': ['skill', 'train'],
}

# The column a sort shows, added by default when it would be hidden.
SORT_COLUMNS: Dict[str, str] = {
    'combatlevel': 'level',
    'exprate': 'exprate',
    'coins': 'coins',
    'resttime': 'rest',
    'island': 'island',
    'training': 'training',
    'status': 'status',
    'dps': 'dps',
    'clan': 'clan',
    'pet': 'pet',
}


def _all_columns(exp_series: Mapping[str, ExpSeries]) -> Dict[str, Column]:
    return {
        'level': ("C.LEVEL", True, 7, lambda c: str(c.combat_level)),
        'status': ("STATUS", False, 7, status_text),
        'island': ("ISLAND", False, 8, island_text),
        'rest': ("RstTIME", True, 7, rested_text),
        'coins': ("COINS", True, 15, lambda c: f"{c.coins:,}"),
        'dps': ("DPS", True, 0, dps_text),
        'clan': ("CLAN", False, 0, lambda c: c.clan),
        'pet': ("PET", False, 0, pet_text),
        'title': ("TITLE", False, 0, lambda c: c.title),
        'exprate': ("XP RATE", True, 17, lambda c: f"{round(exp_rate(exp_series.get(c.id))):,} exp/h"),
        'graph': ("GRAPH (10min)", False, GRAPH_WIDTH, lambda c: graph_text(exp_series.get(c.id))),
        'training': ("TRAINING SKILL", False, 0, training_text),
    }


def default_columns(players: Sequence[Character], sort_by: str = "name") -> List[str]:
    """The columns shown without `columns=`. DPS and clan show when some player has
    something in them, decided over all players so every group lines up the same.
    Pet and title show only when sorting by them."""
    shown = {
        'dps': any(combat_rate(c) > 0 for c in players),
        'clan': any(c.clan for c in players),
        'pet': False,
        'title': False,
    }
    sort_column = SORT_COLUMNS.get(sort_by)
    return [name for name in COLUMN_CHOICES if shown.get(name, True) or name == sort_column]


def table_columns(players: Sequence[Character], exp_series: Mapping[str, ExpSeries],
                  selected: Sequence[str] | None = None, sort_by: str = "name") -> List[Column]:
    """USER NAME, then the `selected` columns in that order, or the default ones."""
    names = list(selected) if selected is not None else default_columns(players, sort_by)
    every = _all_columns(exp_series)
    return [("USER NAME", False, 24, lambda c: c.user_name)] + [every[n] for n in names]


def _widths(players: Sequence[Character], columns: Sequence[Column]) -> List[int]:
    widths = [
        max([len(h), w] + [len(cell(c)) for c in players])
        for h, _, w, cell in columns
    ]
    # The last column isn't padded: nothing follows it to line up with.
    widths[-1] = 0
    return widths


def _fit(text: str, width: int, right: bool) -> str:
    return text.rjust(width) if right else text.ljust(width)


def dot_fill(text: str) -> str:
    """Fill each run of three or more spaces with dots on even columns, keeping a
    space at each end of the run, so dots in rows above each other line up."""
    def repl(m: re.Match) -> str:
        start, end = m.span()
        if end - start <= 2:
            return m.group(0)
        inner = "".join("." if i % 2 == 0 else " " for i in range(start + 1, end - 1))
        return f" {inner} "

    return re.sub(r" +", repl, text)


def render_player_list(
    channel_name: str,
    players: Sequence[Character],
    exp_series: Mapping[str, ExpSeries],
    *,
    total_count: int,
    multiplier: Mapping[str, Any],
    village: Mapping[str, Any],
    event_text: str,
    tower: Mapping[str, Any] | None = None,
    sort_by: str = "name",
    group_by: str = "none",
    columns: Sequence[str] | None = None,
    now: datetime | None = None,
) -> str:
    """The whole paste. `players` are the ones left after the name filter, and
    `exp_series` is keyed by character id. `columns` names the columns after USER
    NAME, in order (see `COLUMN_CHOICES`); None shows the default ones."""
    now = now or datetime.now(timezone.utc)
    players = sort_players(players, sort_by, exp_series)
    filtered = len(players) != total_count

    out = [utils.strjoin(
        " ",
        f"Player info for {channel_name}",
        "(filtered)" if filtered else "",
        f"(as of {now.strftime('%d %b %Y %H:%M:%S UTC')})",
    ), ""]
    out.append(f"Global multiplier: {multiplier_text(multiplier)}")
    out.append(f"Boosts: {village.get('boost') or 'none'}")
    out.append(f"Current event: {event_text}")
    tower_line = tower_summary(tower)
    if tower_line:
        out.append(f"Tower: {tower_line}")
    out.append("")

    table = table_columns(players, exp_series, columns, sort_by)
    widths = _widths(players, table)
    notes = {c.id: notes_for(c, exp_series.get(c.id)) for c in players}

    header = "  ".join(_fit(h, w, r) for (h, r, _, _), w in zip(table, widths))
    out.append(utils.fill_whitespace(f"A {header}  ", "-"))

    first = True
    for group, members in group_players(players, group_by).items():
        if group:
            if first:
                out.append("")
            out.append(f"{group} ({len(members)}) --- -- -- - -")
        first = False
        for c in members:
            cells = "  ".join(_fit(cell(c), w, r) for (_, r, _, cell), w in zip(table, widths))
            out.append(dot_fill(f"{action_symbol(notes[c.id])} {cells.rstrip()}  "))
        out.append("")

    with_notes = [c for c in players if notes[c.id]]
    if with_notes:
        name_width = max(24, max(len(c.user_name) for c in with_notes))
        out.append("Required actions for characters:")
        for c in with_notes:
            out.append(dot_fill(f"{c.user_name.ljust(name_width)}  {notes[c.id]}"))
        out.append("")

    if not filtered:
        out.append(f"{utils.pl2(total_count, 'player', 'players')} total")
    else:
        out.append(f"{len(players)}/{total_count} {utils.pl2(len(players), 'player', 'players', False)} total")
    return "\n".join(out) + "\n"
