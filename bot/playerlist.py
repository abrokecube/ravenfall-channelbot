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

import math
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Sequence
from urllib.parse import quote, urlencode

import ravenpy
from ravenpy import Islands, Skills

from utils import utils
from utils.format_time import TimeSize, format_seconds

from . import braille, eventinfo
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
    # The tower is a place, shown in the ISLAND column (island_text).
    if c.in_onsen:
        where = "resting"
    return where


def status_rank(c: Character) -> int:
    # The precedence of status_text, most important first.
    flags = (c.in_onsen, c.in_dungeon, c.in_ravebridge, c.in_duel, c.in_arena, c.in_raid)
    for rank, flag in enumerate(flags):
        if flag:
            return rank
    return len(flags)


def tower_text(c: Character) -> str:
    """Where in the tower: `Tower 2-4` (floor 2, part 4), the tower town's name, or ""."""
    if c.in_tower_town:
        return c.tower_town or "Tower town"
    if not c.in_tower:
        return ""
    if c.tower_floor and c.tower_part:
        return f"Tower {c.tower_floor}-{c.tower_part}"
    if c.tower_floor:
        return f"Tower {c.tower_floor}"
    return "Tower"


def island_text(c: Character) -> str:
    """The island, `Sailing`, or where in the tower (`tower_text`)."""
    if tower := tower_text(c):
        return tower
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
    """The latest EXP/hour of an EXP/second series."""
    return float(series[-1][1]) * 3600 if series else 0.0


def exp_rate_text(series: ExpSeries | None) -> str:
    """The latest EXP/hour, like `27,172,800 exp/h`."""
    return f"{round(exp_rate(series)):,} exp/h"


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
    try:
        return braille.simple_line_graph(
            series, max_gap=30, width=GRAPH_WIDTH, fill_type=1, hard_min_val=1, monospace=True
        )
    except (ValueError, ZeroDivisionError):
        return " " * GRAPH_WIDTH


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

def sort_keys(exp_series: Mapping[str, ExpSeries]) -> Dict[str, Callable[[Character], Any]]:
    """The key of each sort, by `SORT_CHOICES` name. Each sorts the natural way
    first (most coins, highest level), with the name to break ties."""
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
        # The tower's floors by step through the tower, then its towns by band.
        if c.in_tower_town:
            return (3, c.tower_town_band, 0)
        if c.in_tower:
            return (2, c.tower_step, c.tower_floor)
        return (4, 0, 0)

    return {
        'name': lambda c: name(c),
        'combatlevel': lambda c: (-c.combat_level, name(c)),
        'exprate': lambda c: (-exp_rate(exp_series.get(c.id)), name(c)),
        'coins': lambda c: (-c.coins, name(c)),
        'resttime': lambda c: (-c.rested_time.total_seconds(), name(c)),
        'island': lambda c: (island_key(c), name(c)),
        'training': lambda c: (training_key(c), name(c)),
        'status': lambda c: (status_rank(c), name(c)),
        'dps': lambda c: (-combat_rate(c), name(c)),
        'damage': lambda c: (-c.total_damage, name(c)),
        'kills': lambda c: (-c.kills, name(c)),
        'clan': lambda c: (not c.clan, c.clan.lower(), name(c)),
        'pet': lambda c: (not (c.pet_species or c.pet_name), -c.pet_level, c.pet_species.lower(), name(c)),
    }


def sort_players(players: Sequence[Character], sort_by: str,
                 exp_series: Mapping[str, ExpSeries]) -> List[Character]:
    key = sort_keys(exp_series).get(sort_by)
    return sorted(players, key=key) if key else list(players)


def training_group(c: Character) -> str:
    return c.training.name if c.training else "Not training"


def clan_group(c: Character) -> str:
    return c.clan or "No clan"


def training_group_order(g: str):
    # Skills with no place in the list come after the others, before "Not training".
    if g == "Not training":
        return (len(TRAINING_GROUPS) + 1, g)
    return (TRAINING_GROUPS.index(g) if g in TRAINING_GROUPS else len(TRAINING_GROUPS), g)


def island_group_order(g: str):
    if g in ISLAND_GROUPS:
        return (0, ISLAND_GROUPS.index(g), 0)
    if g.startswith("Tower floor "):
        return (1, 0, int(g.rsplit(" ", 1)[1]))
    tail = ["In the tower", "Unknown"]
    return (2, tail.index(g) if g in tail else -1, 0)


def clan_group_order(g: str):
    return (g == "No clan", g.lower())


# group_by name -> (a player's group, the groups' order)
GROUPINGS: Dict[str, tuple[Callable[[Character], str], Callable[[str], Any]]] = {
    'training': (training_group, training_group_order),
    'island': (island_group, island_group_order),
    'clan': (clan_group, clan_group_order),
}


def group_players(players: Sequence[Character], group_by: str) -> Dict[str, List[Character]]:
    """Players by group name, in the order the groups are shown. Empty groups are left out."""
    grouping = GROUPINGS.get(group_by)
    if grouping is None:
        return {"": list(players)} if players else {}
    group_of, order = grouping
    groups: Dict[str, List[Character]] = defaultdict(list)
    for p in players:
        groups[group_of(p)].append(p)
    return _ordered(groups, order)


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


# The highest gate level (RavenNest.Combat.Gates.MaxLevel): the rank bar's right end.
GATE_MAX_LEVEL = 999


def average_combat_level(players: Sequence[Character]) -> int | None:
    """The players' average combat level as the game counts a group's
    (`GateRun.GroupLevel`: whole, at least 1), or None with no players."""
    if not players:
        return None
    return max(1, sum(c.combat_level for c in players) // len(players))


def gate_rank_summary(players: Sequence[Character], tower: Mapping[str, Any] | None) -> Dict[str, Any] | None:
    """The town's average combat level and the gate and break rank it opens now,
    for the `/p/` page's rank bar, or None with no players.

    Gates and breaks both take their rank from the town's average combat level,
    capped by the tower climb (`RavenNest.Combat.Gates.Pick`). `own` is the
    level's rank, `rank` the one after the cap (`cap`, None when unknown), and
    `floors` every rank's lowest level, `[level, rank]` from E to S, up to `max`.
    `text` is the line the page shows above the bar (`gate_rank_text`).
    """
    level = average_combat_level(players)
    if level is None:
        return None
    own = eventinfo.gate_rank_for_level(level)
    cap = eventinfo.tower_gate_rank_cap(tower)
    rank, capped = eventinfo.gate_rank_capped(own, cap)
    summary: Dict[str, Any] = {
        "level": level,
        "own": own,
        "rank": rank,
        "cap": cap,
        "capped": capped,
        "max": GATE_MAX_LEVEL,
        "floors": [[floor, name] for floor, name in eventinfo.GATE_RANKS],
    }
    summary["text"] = gate_rank_text(summary)
    return summary


def gate_rank_text(summary: Mapping[str, Any] | None) -> str:
    """`Avg combat level 237 · B-rank gates and breaks · next: A at 350`, or ""."""
    if not summary:
        return ""
    level, rank, own = summary["level"], summary["rank"], summary["own"]
    parts = [f"Avg combat level {level:,}", f"{rank}-rank gates and breaks"]
    if summary.get("capped"):
        parts.append(f"capped at {rank} by tower ({own} uncapped)")
    else:
        floors = summary.get("floors") or []
        later = [(floor, name) for floor, name in floors if floor > level]
        cap = summary.get("cap")
        order = [name for _, name in floors]
        if later and (cap is None or order.index(later[0][1]) <= order.index(cap)):
            parts.append(f"next: {later[0][1]} at {later[0][0]:,}")
        elif later:
            parts.append(f"capped at {cap} by tower")
    return " · ".join(parts)


def multiplier_text(multiplier: Mapping[str, Any]) -> str:
    mult = int(multiplier.get('multiplier') or 1)
    if mult <= 1:
        return f"{mult}x"
    return (
        f"{mult}x, ends in {format_seconds(multiplier.get('timeleft') or 0, TimeSize.LONG)}, "
        f"event: {multiplier.get('eventname') or 'none'}"
    )


def multiplier_summary(multiplier: Mapping[str, Any]) -> Dict[str, Any]:
    """The global multiplier for the page's green bar (`header.mult`): `fill` is
    the share of its duration left (0 to 1), and the times are text, so the page
    needn't format them. Old games without `duration` get a full bar while it's
    on."""
    mult = int(multiplier.get('multiplier') or 1)
    active = mult > 1
    left = max(0, int(multiplier.get('timeleft') or 0)) if active else 0
    duration = max(0, int(multiplier.get('duration') or 0)) if active else 0
    if duration:
        fill = max(0.0, min(1.0, left / duration))
    else:
        fill = 1.0 if active else 0.0
    # The event (who started it) goes on the line under the bar, so the one
    # above stays short.
    event = str(multiplier.get('eventname') or '') if active else ''
    text = f"Global multiplier {mult}x"
    return {
        "multiplier": mult,
        "event": event,
        "fill": round(fill, 4),
        "left": format_seconds(left, TimeSize.SMALL_SPACES, max_terms=2, include_zero=False) + " left" if active else "inactive",
        "of": f"{round(fill * 100)}% of {format_seconds(duration, TimeSize.SMALL_SPACES, max_terms=2, include_zero=False)}"
              if duration else "",
        "text": text,
    }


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
        'exprate': ("XP RATE", True, 17, lambda c: exp_rate_text(exp_series.get(c.id))),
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
    # A left-aligned last column isn't padded: nothing follows it to line up
    # with. A right-aligned one is, so its cells end where its header does.
    if not columns[-1][1]:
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


# --- [ the site's live page ] -------------------------------------------------

# 2: graph points are [unix time, value], so the site can send only the new ones.
PAYLOAD_VERSION = 2

def _count(n: float) -> str:
    return f"{n:,.0f}" if n else ""


def training_stat(c: Character):
    """The one skill the player trains (a `CharacterStat`), or None when they
    train none or several (All, Melee)."""
    if not c.training or c.training in (Skills.All, Skills.Melee):
        return None
    return c.get_skill(c.training)


def level_progress(c: Character) -> float | None:
    """How far into its level the training skill is, 0 to 1, or None."""
    stat = training_stat(c)
    if stat is None or not stat.total_exp_for_level:
        return None
    return min(1.0, max(0.0, stat.level_exp / stat.total_exp_for_level))


def series_mean(series: ExpSeries | None) -> float:
    """The average value of a series (0 for none): a rate over its whole range."""
    values = [float(v) for _, v in series or () if math.isfinite(float(v))]
    return sum(values) / len(values) if values else 0.0


# The last level of a skill (`ravenpy.experience_for_level` stops there).
MAX_LEVEL = 999


def time_to_level(c: Character, exp_series: ExpSeries | None) -> float | None:
    """Seconds until the training skill's next level at the player's EXP rate over
    the series (the last 10 minutes), or None without one skill, a rate or a
    next level. The rate is all the player's EXP but health's, which is close to
    the one skill's."""
    stat = training_stat(c)
    rate = series_mean(exp_series)
    if stat is None or rate <= 0 or stat.level >= MAX_LEVEL:
        return None
    return max(0.0, stat.total_exp_for_level - stat.level_exp) / rate


def time_to_level_text(seconds: float | None) -> str:
    if seconds is None:
        return ""
    if seconds >= 365 * 86400:
        return "over a year"
    return format_seconds(seconds, TimeSize.SMALL, 2) if seconds >= 1 else "0s"


def kill_rate_text(rate: float) -> str:
    """Kills per minute: one decimal under 10 (a slow fight's 0.4), whole above, "" for none."""
    if rate <= 0:
        return ""
    return f"{rate:.1f}" if rate < 10 else f"{rate:,.0f}"


def idle_text(c: Character) -> str:
    """Time since the player's last command, "" without one."""
    seconds = c.command_idle_time
    return format_seconds(seconds, TimeSize.SMALL, 2) if seconds and seconds >= 1 else ""


def levels_gained_text(gained: Mapping[str, int] | None) -> str:
    """`+3 Mining, +1 Attack` (most first), or ""."""
    if not gained:
        return ""
    ordered = sorted(gained.items(), key=lambda kv: (-kv[1], kv[0]))
    return ", ".join(f"+{n} {stat.capitalize()}" for stat, n in ordered)


def auto_count_text(count: int) -> str:
    """An `AutoJoin.Raid` or `AutoJoin.Dungeon` count (v0.9.8.4a): `∞` for always (-1),
    the joins left, or "" when off."""
    if count < 0:
        return "∞"
    return f"{count:,}" if count else ""


def auto_count_key(count: int) -> int:
    """An auto join count's sort key: always first, then the most joins left, off last."""
    return -(1 << 31) if count < 0 else -count


def target_text(c: Character) -> str:
    item = c.target_item.item if c.target_item is not None else None
    return getattr(item, "name", "") or ""


# The page's columns after USER NAME: the paste's, then the ones only the page has.
# (header, right aligned, cell)
_PAGE_ONLY_COLUMNS: Dict[str, tuple[str, bool, Callable[[Character], str]]] = {
    'damage': ("DAMAGE", True, lambda c: _count(c.total_damage)),
    'kills': ("KILLS", True, lambda c: _count(c.kills)),
    'hps': ("HPS", True, lambda c: f"{c.hps:,.0f}" if c.hps > 0 else ""),
    'lvlpct': ("LVL %", True, lambda c: "" if level_progress(c) is None else f"{level_progress(c):.1%}"),
    'idle': ("IDLE", True, idle_text),
    'bighit': ("BIG HIT", True, lambda c: _count(c.biggest_hit)),
    'healed': ("HEALED", True, lambda c: _count(c.total_healing)),
    'bigheal': ("BIG HEAL", True, lambda c: _count(c.biggest_heal)),
    'hp': ("HP", True, lambda c: _count(c.hp)),
    'target': ("TARGET", False, target_text),
    'petlv': ("PET LV", True, lambda c: _count(c.pet_level)),
    'pets': ("PETS", True, lambda c: _count(c.pet_count)),
    'autoraid': ("A.RAID", True, lambda c: auto_count_text(c.auto_raid)),
    'autodungeon': ("A.DUNG", True, lambda c: auto_count_text(c.auto_dungeon)),
    'autotower': ("A.TWR", False, lambda c: "on" if c.auto_tower else ""),
    'autorest': ("A.REST", False, lambda c: "on" if c.auto_rest else ""),
}

# The page's graphs beyond EXP, DPS and HPS: column id -> (series kind, header).
# Their series come from `playerseries.player_query`, by kind, in the payloads'
# `extra_series`.
EXTRA_GRAPHS: Dict[str, tuple[str, str]] = {
    'coingraph': ("coins", "COINS/H GRAPH (10min)"),
    'killgraph': ("kills", "KILLS/MIN GRAPH (10min)"),
    'restgraph': ("rest", "RESTED GRAPH (10min)"),
    'levelgraph': ("level", "LEVEL GRAPH (10min)"),
}
# Each kind's points: (scale, exact). Rested time goes in hours; levels whole and
# exact (`state_points`), since `_graph_value`'s 3 figures would hide a level up.
EXTRA_SERIES_POINTS: Dict[str, tuple[float, bool]] = {
    "coins": (1.0, False),
    "kills": (1.0, False),
    "rest": (1 / 3600, False),
    "level": (1.0, True),
}


def extra_points(kind: str, series: ExpSeries | None, now_ts: float, seconds: int | None = None,
                 slack: float = 30) -> List[List[float]]:
    """A `EXTRA_GRAPHS` kind's points over `seconds` (`GRAPH_SECONDS`) for the
    page: [] for coins, kills and rested time that stay at 0 (like DPS and HPS)."""
    seconds = GRAPH_SECONDS if seconds is None else seconds
    scale, exact = EXTRA_SERIES_POINTS[kind]
    if exact:
        return state_points(series, now_ts, seconds, slack)
    return nonzero_points(graph_points(series, now_ts, scale, seconds, slack))

# The skills whose levels each row carries (`skills`), in this order: combat
# skills first, as in the game. The page makes two columns of each, the level
# and the level with its bonus (`<skill>` and `<skill>_b`), and their cells and
# sort keys, so the payload has only the numbers.
SKILL_COLUMNS: List[Skills] = [
    Skills.Attack, Skills.Defense, Skills.Strength, Skills.Health, Skills.Magic, Skills.Ranged,
    Skills.Healing, Skills.Woodcutting, Skills.Fishing, Skills.Mining, Skills.Crafting, Skills.Cooking,
    Skills.Farming, Skills.Slayer, Skills.Sailing, Skills.Gathering, Skills.Alchemy, Skills.Taming,
]


def permille(fraction: float) -> int:
    """`fraction` in tenths of a percent, as `f"{fraction:.1%}"` shows it (0.4719 is 472).

    Python formats `.1%` as `fraction * 100` to one decimal, so this reads that text back.
    """
    try:
        text = f"{fraction * 100:.1f}"
        return int(text.replace(".", ""))
    except (ValueError, OverflowError):
        return 0


def permille_text(p: int) -> str:
    """Tenths of a percent as `47.2%`: `f"{fraction:.1%}"` for `p = permille(fraction)`.
    `players.js` has the same (`permilleText`)."""
    sign = "-" if p < 0 else ""
    p = abs(p)
    return f"{sign}{p // 10}.{p % 10}%"


def stat_permille(stat) -> int:
    """How far a `CharacterStat` is into its level, in the tenths of a percent the
    training cell shows (`training_text`)."""
    return permille(stat.level_exp / stat.total_exp_for_level) if stat.total_exp_for_level else 0


def skill_levels(c: Character) -> List[List[int]]:
    """[level, level with bonus, progress into the level in tenths of a percent
    (`stat_permille`)] of each of `SKILL_COLUMNS`. The progress moves only when
    the training cell's percent does, so a delta leaves most rows' skills alone."""
    out = []
    for skill in SKILL_COLUMNS:
        stat = c.get_skill(skill)
        out.append([stat.level, stat.max_level, stat_permille(stat)])
    return out


def training_indexes(c: Character) -> List[int] | None:
    """The `SKILL_COLUMNS` index of each skill in the training cell (`training_text`),
    in order, so the page can build the cell from `skills`; None when one isn't there."""
    out = []
    for stat in c.training_stats:
        if stat.skill not in SKILL_COLUMNS:
            return None
        out.append(SKILL_COLUMNS.index(stat.skill))
    return out


def shown_seconds(seconds: float) -> int:
    """`seconds` cut to what `format_seconds(seconds, SMALL, 2)` shows: whole hours
    from a day on, whole minutes from an hour on, else whole seconds. A sort key
    of it changes only when its cell does, and sorts the same."""
    s = max(0, int(seconds))
    return s - s % shown_unit(s)


def shown_unit(seconds: float) -> int:
    """The smallest unit `format_seconds(seconds, SMALL, 2)` shows, in seconds."""
    return 3600 if seconds >= 86400 else 60 if seconds >= 3600 else 1


def shown_number(text: str) -> float:
    """The number a cell like `1,234`, `1.5` or `8,808,108 exp/h` shows, 0 for ""."""
    m = re.match(r"\d[\d,]*(?:\.\d+)?", text)
    return float(m.group(0).replace(",", "")) if m else 0.0


def _whole(v: float) -> float | int:
    return int(v) if v == int(v) else v


# The sort (`sort_keys`) of each column that has one of its own.
COLUMN_SORTS: Dict[str, str] = {
    'name': 'name',
    'level': 'combatlevel',
    'status': 'status',
    'island': 'island',
    'rest': 'resttime',
    'coins': 'coins',
    'dps': 'dps',
    'damage': 'damage',
    'kills': 'kills',
    'clan': 'clan',
    'pet': 'pet',
    'exprate': 'exprate',
    'graph': 'exprate',
    'dpsgraph': 'dps',
    'training': 'training',
}

# The page's columns in order (the paste's order, with HPS after DPS and the
# DPS and HPS graphs after the EXP one).
PAGE_COLUMN_ORDER = [
    'name', 'level', 'status', 'island', 'rest', 'autoraid', 'autodungeon', 'autotower', 'autorest',
    'restgraph', 'coins', 'coinrate', 'coingraph',
    'dps', 'hps', 'hp', 'clan', 'pet', 'petlv', 'pets', 'title',
    'exprate', 'graph', 'dpsgraph', 'hpsgraph', 'killgraph', 'levelgraph',
    'training', 'lvlpct', 'ttl', 'levels', 'target',
    'damage', 'kills', 'killrate', 'bighit', 'healed', 'bigheal', 'idle', 'notes',
]
# Each column's full name, shown when hovering its header on the page.
COLUMN_TITLES: Dict[str, str] = {
    'name': "User name",
    'level': "Combat level",
    'status': "Status (raid, dungeon, arena, duel, resting...)",
    'island': "Island, or where in the tower (floor-part, or the tower town)",
    'rest': "Rested time left",
    'coins': "Coins",
    'dps': "Damage per second",
    'hps': "Healing per second",
    'clan': "Clan",
    'pet': "Pet",
    'title': "Title",
    'exprate': "Experience per hour",
    'graph': "Experience per hour over time",
    'dpsgraph': "Damage per second over time",
    'hpsgraph': "Healing per second over time",
    'training': "Training skill",
    'damage': "Total damage",
    'kills': "Kills",
    'notes': "Required actions",
    'coinrate': "Coins earned per hour (last 10 min; excludes spending)",
    'coingraph': "Coins earned per hour over time",
    'killgraph': "Kills per minute over time",
    'killrate': "Kills per minute (last 10 minutes)",
    'restgraph': "Rested time remaining (hours)",
    'levelgraph': "Total level across all skills over time",
    'lvlpct': "Progress through current training skill level",
    'ttl': "Estimated time to next level (based on 10-min EXP rate)",
    'levels': "Levels gained in the last 24 hours",
    'target': "Item the player is gathering or crafting",
    'hp': "Current health",
    'petlv': "Pet level",
    'pets': "Pets owned",
    'bighit': "Biggest hit this session",
    'healed': "Total healing this session",
    'bigheal': "Biggest heal this session",
    'idle': "Time since last command",
    'autoraid': "Raids left to auto join (∞: always)",
    'autodungeon': "Dungeons left to auto join (∞: always)",
    'autotower': "Auto joins the tower",
    'autorest': "Auto rest is on",
}
# The points of a graph the page draws: [seconds before the payload's time, value].
GRAPH_SECONDS = 10 * 60

# A `!playerlist` sort as the page's column id.
SORT_TO_COLUMN: Dict[str, str] = {
    sort: col for col, sort in COLUMN_SORTS.items() if col not in ('graph', 'dpsgraph', 'hpsgraph')
}


def status_group(c: Character) -> str:
    """`status_text`, or `none`, for the page's status filter."""
    return status_text(c) or "none"


def _json_key(value: Any) -> Any:
    """A sort key as JSON the page compares the same way: tuples as arrays, bools as 0 and 1."""
    if isinstance(value, tuple):
        return [_json_key(v) for v in value]
    if isinstance(value, bool):
        return int(value)
    return value


def _graph_value(v: float) -> float | int:
    """`v` to 3 significant figures, as an int when whole: a graph needs no more, and the payload is smaller."""
    if v == 0 or not math.isfinite(v):
        return 0
    r = round(v, 2 - math.floor(math.log10(abs(v))))
    return int(r) if r == int(r) else r


def graph_points(
    series: ExpSeries | None, now_ts: float, scale: float = 1.0, seconds: int = GRAPH_SECONDS, slack: float = 30,
) -> List[List[float]]:
    """The last `seconds` of `series` for the page's SVG graph: [unix time, value * scale].

    The times are whole seconds; the page draws them against the payload's `at`.
    The window starts at a whole second, the one the site's deltas use
    (`web/playerdelta.py`).
    """
    points: List[List[float]] = []
    oldest = math.floor(now_ts) - seconds - slack
    for t, v in series or ():
        if oldest <= float(t) <= now_ts + slack:
            points.append([round(float(t)), _graph_value(float(v) * scale)])
    return points


def state_points(
    series: ExpSeries | None, now_ts: float, seconds: int = GRAPH_SECONDS, slack: float = 30,
) -> List[List[int]]:
    """`graph_points` for a player's state codes (`playerseries.STATE_CODE`):
    the same window, but each code whole and exact (`_graph_value` would round it)."""
    points: List[List[int]] = []
    oldest = math.floor(now_ts) - seconds - slack
    for t, v in series or ():
        if oldest <= float(t) <= now_ts + slack and math.isfinite(float(v)):
            points.append([round(float(t)), int(v)])
    return points


def nonzero_points(points: List[List[float]]) -> List[List[float]]:
    """`points`, or [] when every value is 0: a DPS or HPS graph of zeros (a player who
    isn't fighting or healing) draws nothing and only makes the payload bigger."""
    return points if any(v != 0 for _, v in points) else []


# The players on no island and not sailing (in a dungeon or the tower), the top
# layer of the town's "where players are" graph.
ELSEWHERE = "place:Elsewhere"


def town_points(
    series: Mapping[str, ExpSeries] | None, now_ts: float, seconds: int | None = None, slack: float = 30,
) -> Dict[str, List[List[float]]]:
    """The town's graphs for the page (`playerseries.query_town`'s series by name)
    over the last `seconds` (`GRAPH_SECONDS`): `players`, `exp` (EXP/hour),
    `events` (codes, exact), `mult` (the global multiplier, exact), `place:<island>`, `place:Sailing`, `place:Elsewhere`
    (the players less those on an island or sailing) and `skill:<stat>` (EXP/hour).

    Places and skills that stay at 0 are left out, and so are empty series.
    """
    seconds = GRAPH_SECONDS if seconds is None else seconds
    series = series or {}
    out: Dict[str, List[List[float]]] = {}
    for name, points in series.items():
        if name in ("events", "mult"):
            found = state_points(points, now_ts, seconds, slack)
        else:
            found = graph_points(points, now_ts, 1.0, seconds, slack)
            if name.startswith(("place:", "skill:")):
                found = nonzero_points(found)
        if found:
            out[name] = found
    # Elsewhere: at each of the players' times with any place counted.
    placed: Dict[float, float] = defaultdict(float)
    counted: set[float] = set()
    for name, points in series.items():
        if name.startswith("place:"):
            for t, v in points:
                placed[t] += float(v)
                counted.add(t)
    elsewhere = [[t, max(0.0, float(v) - placed[t])] for t, v in series.get("players") or () if t in counted]
    found = nonzero_points(graph_points(elsewhere, now_ts, 1.0, seconds, slack))
    if found:
        out[ELSEWHERE] = found
    return out


# The graph ranges the page offers, in seconds. Every payload has the first;
# the others come as history (`build_history_payload`), only while someone
# watches that range.
GRAPH_RANGES = (10 * 60, 30 * 60, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 24 * 3600)
HISTORY_POINTS = 150


def history_step(range_s: int) -> int:
    """Seconds between a history graph's points: about `HISTORY_POINTS` points, never under 20 s."""
    return max(20, round(range_s / HISTORY_POINTS))


def history_refresh(range_s: int) -> float:
    """How often a history range is fetched again: each step, between 1 and 5 minutes."""
    return float(min(300, max(60, history_step(range_s))))


def build_history_payload(
    players: Sequence[Character],
    exp_series: Mapping[str, ExpSeries],
    dps_series: Mapping[str, ExpSeries],
    hps_series: Mapping[str, ExpSeries] | None = None,
    *,
    range_s: int,
    step: int,
    now: datetime | None = None,
    state_series: Mapping[str, ExpSeries] | None = None,
    extra_series: Mapping[str, Mapping[str, ExpSeries]] | None = None,
    town_series: Mapping[str, ExpSeries] | None = None,
) -> Dict[str, Any]:
    """A town's longer graphs for the page: the town's own (`town`, see
    `town_points`; from `town_series`, by name), and each player's EXP/hour, DPS, HPS,
    state codes (`state_points`) and the `EXTRA_GRAPHS` kinds (`extra_series`,
    by kind, then id) over `range_s`, by name.

    Players with no series are left out. DPS, HPS, coins, kills and rested time
    that stay at 0 come as [] (`nonzero_points`); EXP keeps its zeros. Like the
    player payload, no ids.
    """
    now = now or datetime.now(timezone.utc)
    now_ts = now.timestamp()
    hps_series = hps_series or {}
    state_series = state_series or {}
    extra_series = extra_series or {}
    slack = max(30, step)
    rows: Dict[str, Dict[str, List[List[float]]]] = {}
    for c in players:
        graphs = {
            "exp": graph_points(exp_series.get(c.id), now_ts, 3600.0, range_s, slack),
            "dps": nonzero_points(graph_points(dps_series.get(c.id), now_ts, 1.0, range_s, slack)),
            "hps": nonzero_points(graph_points(hps_series.get(c.id), now_ts, 1.0, range_s, slack)),
            "state": state_points(state_series.get(c.id), now_ts, range_s, slack),
        }
        for kind in EXTRA_SERIES_POINTS:
            graphs[kind] = extra_points(kind, (extra_series.get(kind) or {}).get(c.id), now_ts, range_s, slack)
        if any(graphs.values()):
            rows[c.user_name] = graphs
    return {"v": PAYLOAD_VERSION, "range": range_s, "step": step, "at": now.isoformat(), "rows": rows,
            "town_graphs": town_points(town_series, now_ts, range_s, slack)}


def mangrove_header(mangrove: Mapping[str, Any] | None) -> list[str]:
    """The banana island lines for `/p/`'s header: `!event`'s text for each event
    going on, else one line saying it's quiet, with the banana pile when the
    `mangrove` row has it (None on older games or when the town didn't answer)."""
    if texts := eventinfo.mangrove_texts(mangrove):
        return texts
    bananas = eventinfo.bananas_text(mangrove)
    return [f"No pirates or treasure – Bananas: {bananas}" if bananas else "No pirates or treasure"]


def build_player_payload(
    channel_name: str,
    players: Sequence[Character],
    exp_series: Mapping[str, ExpSeries],
    *,
    multiplier: Mapping[str, Any],
    village: Mapping[str, Any],
    event_text: str,
    tower: Mapping[str, Any] | None = None,
    mangrove: Mapping[str, Any] | None = None,
    dps_series: Mapping[str, ExpSeries] | None = None,
    hps_series: Mapping[str, ExpSeries] | None = None,
    now: datetime | None = None,
    state_series: Mapping[str, ExpSeries] | None = None,
    extra_series: Mapping[str, Mapping[str, ExpSeries]] | None = None,
    levels_gained: Mapping[str, Mapping[str, int]] | None = None,
    town_series: Mapping[str, ExpSeries] | None = None,
) -> Dict[str, Any]:
    """The town's players for the site's live page (`/p/<town>`), as JSON.

    `header.rank` is the town's average combat level and the gate and break
    rank it opens (`gate_rank_summary`), for the page's rank bar.
    `header.mangrove` has a line for each banana island event going on, a pirate
    raid or a treasure hunt (`eventinfo.mangrove_texts`, from the v0.9.8.4a
    `mangrove` row), the same text as `!event`, and one quiet line when none is
    (`mangrove_header`), so the page always shows the island.

    `town` has the town's own graphs over the last 10 minutes (`town_points`,
    from `town_series`, `playerseries.query_town`'s series by name).

    `extra_series` has the `EXTRA_GRAPHS` kinds' last 10 minutes (by kind, then
    character id): coins/hour (also the COINS/H column, their average), kills/minute,
    rested seconds and total level. `levels_gained` has each character's levels
    gained in the last day, by skill (`playerseries.query_levels_gained`).

    Every cell is the paste's own text, and each sortable column has the key of
    `sort_keys`, so the page shows and sorts like `!playerlist`, except that
    number and time keys are what their cells show (`shown_seconds`, whole EXP/h,
    tenths of a percent): they change only when the cell does, and players whose
    cells are the same go by name. Rows come sorted by name. Nothing beyond what the paste shows goes in: no
    character ids or raw query rows. `dps_series` and `hps_series` are each
    character's DPS and HPS over the last 10 minutes, by id; each row's
    `series` has the graphs as points the page draws, with [] for a DPS or HPS
    graph that stays at 0 (EXP keeps its zeros), and `state` the player's
    state codes (`state_series`, see `state_points`), which the page draws as
    the graphs' event strip.

    Unlike the paste, whose DPS column shows healing when it's higher, the
    page has DPS (damage only) and HPS columns, each shown when anyone has it.
    Clan and the DPS and HPS graphs are off by default on the page.

    Each row's `skills` has the levels of the skills the payload's `skills`
    names (see `SKILL_COLUMNS`, `skill_levels`); the page makes their columns.
    `train` has the indexes in `skills` of the training cell's skills
    (`training_indexes`), so the page can make that cell too.
    """
    now = now or datetime.now(timezone.utc)
    now_ts = now.timestamp()
    dps_series = dps_series or {}
    hps_series = hps_series or {}
    state_series = state_series or {}
    extra_series = extra_series or {}
    levels_gained = levels_gained or {}
    coin_series = extra_series.get("coins") or {}
    kill_series = extra_series.get("kills") or {}
    has_dps = any(c.dps > 0 for c in players)
    has_hps = any(c.hps > 0 for c in players)
    paste_columns = _all_columns(exp_series)
    keys = sort_keys(exp_series)
    shown = set(default_columns(players)) - {"clan"}  # The page hides clan by default

    columns: List[Dict[str, Any]] = [{"id": "name", "label": "USER NAME", "right": False, "default": True}]
    cells: Dict[str, Callable[[Character], str]] = {"name": lambda c: c.user_name}
    for col_id, (label, right, _, cell) in paste_columns.items():
        columns.append({"id": col_id, "label": label, "right": right, "default": col_id in shown})
        cells[col_id] = cell
    for col_id, (label, right, cell) in _PAGE_ONLY_COLUMNS.items():
        columns.append({"id": col_id, "label": label, "right": right, "default": False})
        cells[col_id] = cell
    cells["dps"] = lambda c: f"{c.dps:,.0f}" if c.dps > 0 else ""
    columns.append({"id": "dpsgraph", "label": "DPS GRAPH (10min)", "right": False, "default": False})
    cells["dpsgraph"] = lambda c: graph_text(dps_series.get(c.id))
    columns.append({"id": "hpsgraph", "label": "HPS GRAPH (10min)", "right": False, "default": False})
    cells["hpsgraph"] = lambda c: graph_text(hps_series.get(c.id))
    for col_id, (kind, label) in EXTRA_GRAPHS.items():
        columns.append({"id": col_id, "label": label, "right": False, "default": False})
        cells[col_id] = lambda c, s=extra_series.get(kind) or {}: graph_text(s.get(c.id))
    columns.append({"id": "coinrate", "label": "COINS/H", "right": True, "default": False})
    cells["coinrate"] = lambda c: _count(round(series_mean(coin_series.get(c.id))))
    columns.append({"id": "killrate", "label": "KILLS/MIN", "right": True, "default": False})
    cells["killrate"] = lambda c: kill_rate_text(series_mean(kill_series.get(c.id)))
    columns.append({"id": "ttl", "label": "TO LEVEL", "right": True, "default": False})
    cells["ttl"] = lambda c: time_to_level_text(time_to_level(c, exp_series.get(c.id)))
    columns.append({"id": "levels", "label": "LEVELS (24h)", "right": False, "default": False})
    cells["levels"] = lambda c: levels_gained_text(levels_gained.get(c.id))
    columns.append({"id": "notes", "label": "NOTES", "right": False, "default": False})
    columns.sort(key=lambda col: PAGE_COLUMN_ORDER.index(col["id"]))
    for col in columns:
        col["title"] = COLUMN_TITLES.get(col["id"], col["label"])
        if col["id"] == "graph":
            col["label"] = "XP RATE GRAPH (10min)"  # The paste's is just "GRAPH"
        elif col["id"] == "dps":
            col["default"] = has_dps
        elif col["id"] == "hps":
            col["default"] = has_hps

    rows: List[Dict[str, Any]] = []
    for c in sort_players(players, "name", exp_series):
        notes = notes_for(c, exp_series.get(c.id))
        row_keys = {col: _json_key(keys[sort](c)) for col, sort in COLUMN_SORTS.items()}
        row_keys["title"] = [not c.title, c.title.lower(), c.user_name.lower()]
        row_keys["notes"] = [not notes, notes.lower(), c.user_name.lower()]
        lower = c.user_name.lower()
        coin_rate = series_mean(coin_series.get(c.id))
        kill_rate = series_mean(kill_series.get(c.id))
        ttl = time_to_level(c, exp_series.get(c.id))
        progress = level_progress(c)
        gained = levels_gained.get(c.id) or {}
        # Numbers as their cells show them, so a key changes only when its cell does
        # (and the site can leave out the ones it can read from the cell, web/playerdelta.py).
        exprate = -round(exp_rate(exp_series.get(c.id)))
        rest = -shown_seconds(c.rested_time.total_seconds())
        dps, hps = -round(c.dps), -round(c.hps)
        coin_key = -round(coin_rate)
        kill_key = -_whole(shown_number(kill_rate_text(kill_rate)))
        row_keys.update({
            "exprate": [exprate, lower],
            "graph": [exprate, lower],
            "rest": [rest, lower],
            "restgraph": [rest, lower],
            "dps": [dps, lower],
            "dpsgraph": [dps, lower],
            "hps": [hps, lower],
            "hpsgraph": [hps, lower],
            "coinrate": [coin_key, lower],
            "coingraph": [coin_key, lower],
            "killrate": [kill_key, lower],
            "killgraph": [kill_key, lower],
            "levelgraph": [-sum(s.level for s in c.stats), lower],
            "ttl": [ttl is None, 0 if ttl is None else shown_seconds(ttl), lower],
            "lvlpct": [progress is None, -permille(progress or 0), lower],
            "levels": [-sum(gained.values()), lower],
            "idle": [-shown_seconds(c.command_idle_time or 0), lower],
            "bighit": [-c.biggest_hit, lower],
            "healed": [-c.total_healing, lower],
            "bigheal": [-c.biggest_heal, lower],
            "hp": [-c.hp, lower],
            "target": [not target_text(c), target_text(c).lower(), lower],
            "petlv": [-c.pet_level, lower],
            "pets": [-c.pet_count, lower],
            "autoraid": [auto_count_key(c.auto_raid), lower],
            "autodungeon": [auto_count_key(c.auto_dungeon), lower],
            "autotower": [not c.auto_tower, lower],
            "autorest": [not c.auto_rest, lower],
        })
        groups = {name: group_of(c) for name, (group_of, _) in GROUPINGS.items()}
        rows.append({
            "name": c.user_name,
            "cells": {**{col: cell(c) for col, cell in cells.items()}, "notes": notes},
            "keys": {k: _json_key(v) for k, v in row_keys.items()},
            "groups": groups,
            "group_keys": {name: _json_key(GROUPINGS[name][1](g)) for name, g in groups.items()},
            "filters": {
                "island": groups["island"],
                "training": groups["training"],
                "status": status_group(c),
                "clan": groups["clan"],
            },
            "level": c.combat_level,
            "series": {
                "exp": graph_points(exp_series.get(c.id), now_ts, 3600.0),
                "dps": nonzero_points(graph_points(dps_series.get(c.id), now_ts)),
                "hps": nonzero_points(graph_points(hps_series.get(c.id), now_ts)),
                "state": state_points(state_series.get(c.id), now_ts),
                **{kind: extra_points(kind, (extra_series.get(kind) or {}).get(c.id), now_ts)
                   for kind in EXTRA_SERIES_POINTS},
            },
            "action": action_symbol(notes).strip(),
            "notes": notes,
            "skills": skill_levels(c),
        })
        train = training_indexes(c)
        if train is not None:
            rows[-1]["train"] = train

    return {
        "v": PAYLOAD_VERSION,
        "status": "ok",
        "town": channel_name,
        "at": now.isoformat(),
        "header": {
            "multiplier": multiplier_text(multiplier),
            "mult": multiplier_summary(multiplier),
            "boosts": str(village.get('boost') or 'none'),
            "event": event_text,
            "tower": tower_summary(tower),
            "rank": gate_rank_summary(players, tower),
            "mangrove": mangrove_header(mangrove),
        },
        "count": len(rows),
        "town_graphs": town_points(town_series, now_ts),
        "columns": columns,
        "skills": [skill.name for skill in SKILL_COLUMNS],
        "rows": rows,
    }


def page_query(*, sort_by: str = "name", group_by: str = "none", columns: Sequence[str] | None = None,
               name_glob: str = "*", invert_glob: bool = False) -> str:
    """The `/p/<town>` query string that opens the page in the command's view, or ""."""
    params: List[tuple[str, str]] = []
    sort_col = SORT_TO_COLUMN.get(sort_by)
    if sort_col and sort_col != "name":
        params.append(("sort", sort_col))
    if group_by in GROUPINGS:
        params.append(("group", group_by))
    if columns is not None:
        params.append(("cols", ",".join(columns)))
    if name_glob and name_glob != "*":
        params.append(("q", name_glob))
        if invert_glob:
            params.append(("not", "1"))
    return urlencode(params, safe=",*?", quote_via=quote)
