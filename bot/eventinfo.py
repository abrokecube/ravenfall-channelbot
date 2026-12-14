"""What the bot knows about a town's v0.9.8 gate (dungeon) or break (raid).

Before v0.9.8.3a the game's query tables didn't describe gates or breaks: their
boss columns read 0 (they looked at the old dungeon and raid bosses), and there
were no columns for a gate's rank, goal or wave or a break's stage or island.
The game's own announcements say all of that, so the bot keeps what they say
here and builds the event text from it together with the `dungeon` and `raid`
query rows. From v0.9.8.3a the boss columns hold the gate's or break's guardian
and the rows have `isgate`, `gate.*`, `progress`, `inbossfight`, `isbreak` and
`break.*`: the text adds the guardian's health, and falls back to those columns
when the bot missed the announcements. The new columns are read with `.get()`,
as towns still on an older game don't have them.

`EventInfo.update()` takes each game message by its `definitions.yaml` key and
its named arguments. The text builders fall back to the query alone when the
bot missed the announcements (it was restarted during the event).

v0.9.8.3a also has the `tower` table (the stream's climb) and the `ravebridge`
table, which `tower_text()` and `ravebridge_text()` describe for `!event`, and
`gate.phase`, `gate.red`, `gate.redsecondsleft` and `gate.racesecondsleft`,
which say when a gate is still loading and how long its clocks have left.

v0.9.8.4a has the one-row `mangrove` table, the banana island: the pile, a
pirate raid (`pirates.*`) and a treasure hunt (`treasure.*`).
`mangrove_texts()` describes the raid and the hunt for `!event`, and
`mangrove_event()` says which one is on, which a restart would lose.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from utils import utils
from utils.format_time import format_seconds

from .models import Dungeon, Raid

# The game names a gate "A C-rank gate to the Crypt" (or "A red ...").
GATE_NAME_MARK = "-rank gate"

# Gate rank thresholds, E to S (RavenNest.Combat.Gates.RankFloor).
GATE_RANKS: tuple[tuple[int, str], ...] = (
    (1, "E"),
    (50, "D"),
    (100, "C"),
    (200, "B"),
    (350, "A"),
    (600, "S"),
)
_GATE_RANK_ORDER: dict[str, int] = {name: idx for idx, (_, name) in enumerate(GATE_RANKS)}

# A red gate is lost when its guardian still stands after this long
# (GateRun.RedGateSeconds).
RED_GATE_SECONDS = 15 * 60

# A break spreads to a second island at this stage (BreakRun.SpreadStage,
# counted from 0; the game's messages count from 1).
BREAK_SPREAD_STAGE = 3

# The game messages `EventInfo.update()` reads.
EVENT_INFO_KEYS = frozenset({
    "dungeon_spawned", "gate_red", "gate_wave", "gate_guardian", "gate_vault_done",
    "gate_race_won", "gate_race_lost", "gate_escort_start", "gate_escort_down",
    "gate_escort_saved", "raid_start", "break_grows", "break_spreads", "break_gone",
})

# v0.9.8.4a tower boss rush. The `tower` table doesn't show it, and between its
# fights the tower is neither in a countdown nor a fight for up to 40 s (120 s
# more to regroup after a lost fight), so a rush counts as running for
# `TOWER_RUSH_IDLE_SECONDS` after its last message, or until it ends.
TOWER_RUSH_KEYS = frozenset({
    "tower_rush_started", "tower_rush_countdown", "tower_rush_won", "tower_rush_retry",
    "tower_rush_skipped", "tower_rush_refused", "tower_rush_away",
})
TOWER_RUSH_END_KEYS = frozenset({
    "tower_rush_done", "tower_rush_stopped", "tower_rush_empty", "tower_rush_held",
})
TOWER_RUSH_IDLE_SECONDS = 5 * 60

# Where a bare `!tower rush` starts (RavenNest.Combat.TowerRush.DefaultFrom):
# 3-1, the first Legendary part, once the stream has beaten it, else 1-1. The
# game's highest beaten part is the climb's step less one, so it starts on
# floor 1 while the `tower` table's step is at most 3-1's.
TOWER_RUSH_DEFAULT_STEP = 21
TOWER_RUSH_WORDS = frozenset(("rush", "bossrush"))
# `!tower rush stop`, `skip`, `info` and their other words start nothing (TowerCommand.cs Rush).
TOWER_RUSH_NOT_STARTS = frozenset((
    "stop", "end", "cancel", "off", "quit", "skip", "next", "info", "status", "time",
))


# `!tower close` and its other words (TowerCommand.cs Handle), and `!tower rush stop`'s
# (TowerCommand.cs Rush). The bot takes both over with a chat vote (bot/cogs/tower_vote.py).
TOWER_CLOSE_WORDS = ("close", "quit", "end", "stop")
TOWER_RUSH_STOP_WORDS = ("stop", "end", "cancel", "off", "quit")


def _tower_action(arguments: str) -> tuple[str, str]:
    """The action word of a `tower_command` and what follows it, read as the game does."""
    text = (arguments or "").strip().lower()
    if text.startswith("vote "):
        text = text[5:].strip()
    action, _, rest = text.partition(" ")
    return action, rest.strip()


def tower_closes(arguments: str) -> bool:
    """Whether a `tower_command` (what followed `!tower`) is `!tower close` or another of its words."""
    action, _ = _tower_action(arguments)
    return action in TOWER_CLOSE_WORDS


def tower_rush_stops(arguments: str) -> bool:
    """Whether a `tower_command` is `!tower rush stop` or another of its words."""
    action, rest = _tower_action(arguments)
    return action in TOWER_RUSH_WORDS and rest in TOWER_RUSH_STOP_WORDS


def tower_close_aliases() -> list[str]:
    """The chat commands the game takes for `!tower close`, without the prefix."""
    return [f"tower {vote}{word}" for vote in ("", "vote ") for word in TOWER_CLOSE_WORDS]


def tower_rush_stop_aliases() -> list[str]:
    """The chat commands the game takes for `!tower rush stop`, without the prefix."""
    return [
        f"tower {vote}{rush} {word}"
        for vote in ("", "vote ")
        for rush in sorted(TOWER_RUSH_WORDS)
        for word in TOWER_RUSH_STOP_WORDS
    ]


def _rush_place_floor(word: str) -> int | None:
    """The floor of a boss rush range's place: "4" floor 4, "3-1" floor 3 part 1."""
    floor = word.split("-", 1)[0]
    return int(floor) if floor.isdigit() else None


def _tower_rush_range(arguments: str) -> str | None:
    """What follows `rush` in a `tower_command` that starts or votes for a boss rush
    ("" for a bare `!tower rush`), or None if the command doesn't start one."""
    text = (arguments or "").strip().lower()
    if text.startswith("vote "):
        text = text[5:].strip()
    action, _, rest = text.partition(" ")
    if action not in TOWER_RUSH_WORDS:
        return None
    rest = rest.strip()
    return None if rest in TOWER_RUSH_NOT_STARTS else rest


def tower_rush_starts(arguments: str) -> bool:
    """Whether a `tower_command` (what followed `!tower`, as RavenBot sends it) would
    start, or vote for, a v0.9.8.4a boss rush. `stop`, `skip`, `info` and their
    other words don't. With a rush on, a bare `!tower rush` joins it instead."""
    return _tower_rush_range(arguments) is not None


def tower_rush_starts_on_floor_one(arguments: str, tower: Mapping[str, Any] | None) -> bool:
    """Whether a `tower_command` would start a v0.9.8.4a boss rush on floor 1.

    Reads the words as the game's TowerCommand.cs and
    `RavenNest.Combat.TowerRush.TryParseRange` do: `!tower rush all` and any
    range with a place on floor 1 (`1`, `floor 1`, `1-5`, `3-1 1-4`) start
    there, and a bare `!tower rush` does until the stream has beaten 3-1. A
    bare one counts as allowed when the tower is unknown.

    Args:
        arguments: What followed `!tower`, as RavenBot sends it.
        tower: Row from the `tower` query table, or None.

    Returns:
        True when the command would start (or vote for) a rush from floor 1.
    """
    rest = _tower_rush_range(arguments)
    if rest is None:
        return False
    words = [word for word in re.split(r"[ ,]+", rest) if word]
    places = [
        word for i, word in enumerate(words)
        if word not in ("to", "until", "-", "..")
        and not (word in ("floor", "f") and i + 1 < len(words))
    ]
    if not places:
        if not isinstance(tower, Mapping) or tower.get("allcleared"):
            return False
        step = _int(tower.get("step"))
        return step is not None and 0 < step <= TOWER_RUSH_DEFAULT_STEP
    if places == ["all"]:
        return True
    return any(_rush_place_floor(place) == 1 for place in places)

GOAL_BOSS = "boss"
GOAL_WAVES = "waves"
GOAL_RACE = "race"
GOAL_VAULT = "vault"
GOAL_ESCORT = "escort"

_WAVES_GOAL = re.compile(r"hold out against (\d+) waves")
_RACE_GOAL = re.compile(r"race the clock.*\((\d+):(\d{2})\)")


def _int(value: Any) -> int | None:
    try:
        return int(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _capitalize(text: str) -> str:
    return text[:1].upper() + text[1:]


def parse_goal(goal: str) -> tuple[str, int | None, int | None]:
    """The goal's kind, a waves goal's wave count, and a race's seconds.

    `goal` is the game's own text (Localization.UI_GATE_GOAL_*).
    """
    if m := _WAVES_GOAL.search(goal):
        return GOAL_WAVES, int(m.group(1)), None
    if m := _RACE_GOAL.search(goal):
        return GOAL_RACE, None, int(m.group(1)) * 60 + int(m.group(2))
    if "vault" in goal:
        return GOAL_VAULT, None, None
    if "lost villager" in goal:
        return GOAL_ESCORT, None, None
    return GOAL_BOSS, None, None


@dataclass
class GateInfo:
    name: str | None = None
    floor: int | None = None
    goal: str | None = None
    goal_kind: str | None = None
    guardian: str | None = None
    guardian_level: int | None = None
    red: bool = False
    wave: int | None = None
    waves: int | None = None
    guardian_phase: bool = False
    race_seconds: int | None = None
    race_result: str | None = None  # "won" or "lost"
    vault_open: bool = False
    escort_name: str | None = None
    escort_state: str | None = None  # "alive", "lost" or "saved"


@dataclass
class BreakInfo:
    name: str | None = None
    guardian: str | None = None
    guardian_level: int | None = None
    island: str | None = None
    spread_island: str | None = None
    stage: int = 1
    from_gate: str | None = None


class EventInfo:
    """The current gate and break of one town, from the game's announcements."""

    def __init__(self):
        self.gate: GateInfo | None = None
        self.brk: BreakInfo | None = None

    def _gate(self) -> GateInfo:
        # A message about a gate the bot never saw announced (it restarted
        # during the gate) still says something worth keeping.
        if self.gate is None:
            self.gate = GateInfo()
        return self.gate

    def _break(self) -> BreakInfo:
        if self.brk is None:
            self.brk = BreakInfo()
        return self.brk

    def clear_gate(self):
        self.gate = None

    def clear_break(self):
        self.brk = None

    def update(self, key: str, args: Mapping[str, Any]):
        """Takes one game message: its definitions key and named arguments."""
        if key == "dungeon_spawned":
            if "gate" not in args:
                self.gate = None  # a classic dungeon
                return
            goal = _text(args.get("goal"))
            kind, waves, race_seconds = parse_goal(goal or "")
            self.gate = GateInfo(
                name=_text(args.get("gate")),
                floor=_int(args.get("floor")),
                goal=goal,
                goal_kind=kind if goal else None,
                guardian=_text(args.get("boss")),
                guardian_level=_int(args.get("level")),
                waves=waves,
                race_seconds=race_seconds,
            )
        elif key == "gate_red":
            self._gate().red = True
        elif key == "gate_wave":
            gate = self._gate()
            gate.wave = _int(args.get("wave"))
            gate.waves = _int(args.get("waves")) or gate.waves
            gate.goal_kind = gate.goal_kind or GOAL_WAVES
        elif key == "gate_guardian":
            gate = self._gate()
            gate.guardian_phase = True
            gate.guardian = _text(args.get("boss")) or gate.guardian
            gate.guardian_level = _int(args.get("level")) or gate.guardian_level
        elif key == "gate_vault_done":
            gate = self._gate()
            gate.vault_open = True
            gate.guardian_phase = True
            gate.goal_kind = gate.goal_kind or GOAL_VAULT
        elif key == "gate_race_won":
            self._gate().race_result = "won"
        elif key == "gate_race_lost":
            self._gate().race_result = "lost"
        elif key == "gate_escort_start":
            gate = self._gate()
            gate.escort_name = _text(args.get("name"))
            gate.escort_state = "alive"
            gate.goal_kind = gate.goal_kind or GOAL_ESCORT
        elif key == "gate_escort_down":
            gate = self._gate()
            gate.escort_name = _text(args.get("name")) or gate.escort_name
            gate.escort_state = "lost"
        elif key == "gate_escort_saved":
            gate = self._gate()
            gate.escort_name = _text(args.get("name")) or gate.escort_name
            gate.escort_state = "saved"
        elif key == "raid_start":
            if "island" in args:
                from_gate = self.brk.from_gate if self.brk and not self.brk.name else None
                name = _text(args.get("name"))
                self.brk = BreakInfo(
                    name=name,
                    guardian=name.split(": ", 1)[1] if name and ": " in name else None,
                    guardian_level=_int(args.get("level")),
                    island=_text(args.get("island")),
                    from_gate=from_gate,
                )
            elif "gate" in args:
                # "Nobody went into {gate}. It breaks!" comes with the break's own
                # announcement, before or after it.
                self._break().from_gate = _text(args.get("gate"))
            else:
                self.brk = None  # a classic raid
        elif key == "break_grows":
            brk = self._break()
            brk.stage = _int(args.get("stage")) or brk.stage
            brk.guardian = brk.guardian or _text(args.get("boss"))
        elif key == "break_spreads":
            brk = self._break()
            brk.spread_island = _text(args.get("island"))
            brk.stage = max(brk.stage, BREAK_SPREAD_STAGE)
            brk.guardian = brk.guardian or _text(args.get("boss"))
        elif key == "break_gone":
            self.brk = None

    def is_gate(self, dungeon: Dungeon | None) -> bool:
        if dungeon and "isgate" in dungeon:  # v0.9.8.3a
            return bool(dungeon["isgate"])
        return self.gate is not None or GATE_NAME_MARK in ((dungeon or {}).get("name") or "").lower()

    def is_break(self, raid: Raid | None) -> bool:
        if raid and "isbreak" in raid:  # v0.9.8.3a
            return bool(raid["isbreak"])
        # Before v0.9.8.3a a break's guardian was not in the boss columns, which read 0.
        return self.brk is not None or bool(raid and not raid["boss"]["maxhealth"])


def _guardian(name: str | None, level: int | None) -> str | None:
    if not name:
        return None
    return f"{name} (lvl {level:,})" if level else name


def _boss(row: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return (row or {}).get("boss") or {}


def query_guardian(row: Mapping[str, Any] | None) -> str | None:
    """The guardian named by the query's boss columns (v0.9.8.3a)."""
    boss = _boss(row)
    return _guardian(_text(boss.get("name")), _int(boss.get("combatlevel")))


def guardian_health(row: Mapping[str, Any] | None) -> str | None:
    """'1,234/5,000 (24.7%)' while the guardian stands (v0.9.8.3a), else None."""
    boss = _boss(row)
    max_health = _int(boss.get("maxhealth")) or 0
    if max_health <= 0:
        return None
    health = max(0, _int(boss.get("health")) or 0)
    return f"{health:,}/{max_health:,} ({health / max_health:.1%})"


def gate_row(dungeon: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """The `gate.*` columns of a dungeon row (v0.9.8.3a), or {}."""
    row = (dungeon or {}).get("gate")
    return row if isinstance(row, Mapping) else {}


def gate_loading(dungeon: Mapping[str, Any] | None) -> bool:
    """A gate whose place is still loading (v0.9.8.3a).

    It has no enemies until its place is filled, so without `gate.phase` the
    dungeon row looks like no event at all.
    """
    return bool(dungeon and dungeon.get("isgate") and gate_row(dungeon).get("phase") == "Loading")


def gate_name(gate: GateInfo | None, dungeon: Dungeon) -> str:
    return (gate.name if gate else None) or dungeon.get("name") or "A gate"


def gate_loading_text(gate: GateInfo | None, dungeon: Dungeon) -> str:
    return f"GATE: {gate_name(gate, dungeon)} is being prepared..."


def gate_is_red(gate: GateInfo | None, dungeon: Mapping[str, Any] | None) -> bool:
    return bool((gate is not None and gate.red) or gate_row(dungeon).get("red"))


def red_seconds_left(dungeon: Mapping[str, Any], elapsed: float) -> float:
    """The game's own red gate clock (v0.9.8.3a), else worked out from the elapsed time."""
    left = _float(gate_row(dungeon).get("redsecondsleft"))
    if left is None:
        left = RED_GATE_SECONDS - elapsed
    return max(0.0, left)


def gate_waiting_text(gate: GateInfo | None, dungeon: Dungeon) -> str:
    """A gate that is open and waiting for players."""
    name = gate_name(gate, dungeon)
    if gate and gate.floor:
        name += f" (floor {gate.floor:,})"
    parts = [f"GATE: {name} starting in {format_seconds(dungeon['secondsuntilstart'])}"]
    if gate and gate.goal:
        parts.append(_capitalize(gate.goal))
    if guardian := (_guardian(gate.guardian, gate.guardian_level) if gate else None) or query_guardian(dungeon):
        parts.append(f"Guardian: {guardian}")
    parts.append(f"Players: {dungeon['players']:,}")
    return " – ".join(parts)


def gate_progress(gate: GateInfo | None, dungeon: Dungeon | None = None) -> str | None:
    # The game's own progress line ("Wave 2 of 3", "Room 1 of 4, 3:12"), v0.9.8.3a.
    # It also says what the goal adds: the race's clock, the vault's chests, the
    # lost villager's health.
    game_progress = _text((dungeon or {}).get("progress"))
    if gate is None:
        return game_progress
    if gate.guardian_phase:
        return f"Guardian: {gate.guardian}" if gate.guardian else "Guardian"
    if game_progress:
        return game_progress
    if gate.wave and gate.waves:
        return f"Wave {gate.wave}/{gate.waves}"
    if gate.goal_kind and gate.goal_kind != GOAL_WAVES:
        return "Clearing the way"
    return None


def gate_goal_state(
    gate: GateInfo | None, elapsed: float, dungeon: Mapping[str, Any] | None = None,
    progress_shown: bool = False,
) -> str | None:
    """How the goal stands. With `progress_shown` the game's progress line is in
    the text already, with the race's clock and the villager's health."""
    if gate is None:
        return None
    if gate.goal_kind == GOAL_RACE:
        if gate.race_result == "won":
            return "Race: won"
        if gate.race_result == "lost":
            return "Race: lost"
        if progress_shown:
            return None
        left = _float(gate_row(dungeon).get("racesecondsleft"))  # v0.9.8.3a
        if left is None and gate.race_seconds:
            left = gate.race_seconds - elapsed
        if left is not None:
            return f"Race: {format_seconds(max(0, left))} left" if left > 0 else "Race: lost"
    elif gate.goal_kind == GOAL_VAULT and gate.vault_open:
        return "Vault: open"
    elif gate.escort_state and not (progress_shown and gate.escort_state != "saved"):
        who = gate.escort_name or "the villager"
        return f"Escort: {who} {gate.escort_state}"
    return None


def gate_running_text(gate: GateInfo | None, dungeon: Dungeon, time_limit: int) -> str:
    """A gate the players are in."""
    elapsed = dungeon["elapsed"]
    parts = [f"GATE: {gate_name(gate, dungeon)}"]
    progress = gate_progress(gate, dungeon)
    if progress:
        parts.append(progress)
    in_guardian_fight = dungeon.get("inbossfight", gate.guardian_phase if gate else False)
    if in_guardian_fight and (health := guardian_health(dungeon)):
        parts.append(f"Guardian HP: {health}")
    progress_shown = bool(progress) and progress == _text(dungeon.get("progress"))
    if goal_state := gate_goal_state(gate, elapsed, dungeon, progress_shown):
        parts.append(goal_state)
    # The query's enemy total counts the guardian, its alive count does not,
    # and in a waves gate the total changes each wave: only the alive count
    # means something.
    parts.append(f"Enemies: {dungeon['enemiesalive']:,}")
    parts.append(f"Players: {dungeon['playersalive']:,}/{dungeon['players']:,}")
    parts.append(f"Elapsed time: {format_seconds(elapsed)}")
    if gate_is_red(gate, dungeon):
        parts.append(f"Time left: {format_seconds(red_seconds_left(dungeon, elapsed))}")
    else:
        parts.append(f"Time limit: {format_seconds(time_limit)}")
    return " – ".join(parts)


def gate_start_notification(gate: GateInfo | None, dungeon: Dungeon) -> str:
    parts = [f"GATE – {gate_name(gate, dungeon)}"]
    if guardian := (_guardian(gate.guardian, gate.guardian_level) if gate else None) or query_guardian(dungeon):
        parts.append(f"Guardian: {guardian}")
    parts.append(f"Enemies: {dungeon['enemiesalive']:,}")
    parts.append(f"Players: {dungeon['players']:,}")
    return " – ".join(parts)


def gate_available_message(gate: GateInfo | None, dungeon: Dungeon) -> str:
    """For towns whose RavenBot announcements are muted."""
    name = gate_name(gate, dungeon)
    if gate and gate.floor:
        name += f" (floor {gate.floor:,})"
    msg = f"{name} is available!"
    boss = _boss(dungeon)
    if gate and gate.guardian:
        guardian, level = gate.guardian, gate.guardian_level
    else:
        guardian, level = _text(boss.get("name")), _int(boss.get("combatlevel"))
    if guardian:
        level = f", level {level:,}" if level else ""
        msg += f" Guardian: {guardian}{level}."
    msg += " Type !dungeon to join."
    if dungeon["players"]:
        msg += f" {utils.pl2(dungeon['players'], 'player has', 'players have')} joined."
    return msg


def _break_title(brk: BreakInfo | None) -> str | None:
    if brk is None or not brk.name:
        return None
    title = brk.name
    if brk.guardian_level:
        title += f" (lvl {brk.guardian_level:,})"
    if brk.island:
        title += f" on {brk.island}"
        if brk.spread_island:
            title += f" (+{brk.spread_island})"
    return title


def query_break_title(raid: Raid | None) -> str | None:
    """The break's title from the query (v0.9.8.3a), for when the bot missed its announcement."""
    title = query_guardian(raid)
    if title is None:
        return None
    if island := _text(_boss(raid).get("island")):
        title += f" on {island}"
        if spread := _text(((raid or {}).get("break") or {}).get("spreadisland")):
            title += f" (+{spread})"
    return title


def break_stage(brk: BreakInfo | None, raid: Raid | None) -> int | None:
    if brk:
        return brk.stage
    # The query counts stages from 0, the game's messages from 1.
    stage = _int(((raid or {}).get("break") or {}).get("stage"))
    return None if stage is None else stage + 1


def break_running_text(brk: BreakInfo | None, raid: Raid) -> str:
    title = _break_title(brk) or query_break_title(raid)
    parts = [f"BREAK: {title}" if title else "BREAK"]
    if (stage := break_stage(brk, raid)) is not None:
        parts.append(f"Stage {stage}")
    if health := guardian_health(raid):
        parts.append(f"Guardian HP: {health}")
    parts.append(f"Players: {raid['players']:,}")
    parts.append(f"Time left: {format_seconds(raid['timeleft'])}")
    return " – ".join(parts)


def break_start_notification(brk: BreakInfo | None, raid: Raid) -> str:
    title = _break_title(brk) or query_break_title(raid) or "a break is loose"
    return f"BREAK – {title} – {utils.pl2(raid['players'], 'player has', 'players have')} joined"


def break_available_message(brk: BreakInfo | None, raid: Raid) -> str:
    """For towns whose RavenBot announcements are muted."""
    if brk and brk.name:
        level = f" (level {brk.guardian_level:,})" if brk.guardian_level else ""
        where = f" on {brk.island}" if brk.island else ""
        msg = f"{brk.name}{level} has broken out{where}! Type !raid to fight it."
    elif name := _text(_boss(raid).get("name")):
        level = _int(_boss(raid).get("combatlevel"))
        level = f" (level {level:,})" if level else ""
        island = _text(_boss(raid).get("island"))
        where = f" on {island}" if island else ""
        msg = f"{name}{level} has broken out{where}! Type !raid to fight it."
    else:
        msg = "A break has started! Type !raid to fight it."
    if raid["players"]:
        msg += f" {utils.pl2(raid['players'], 'player has', 'players have')} joined."
    return msg


# The tower's phases (TowerManager.TowerPhase) with a boss attempt under way.
TOWER_BOSS_PHASES = ("Countdown", "Fight")


def _section(row: Mapping[str, Any] | None, name: str) -> Mapping[str, Any]:
    value = (row or {}).get(name)
    return value if isinstance(value, Mapping) else {}


def tower_place(tower: Mapping[str, Any]) -> str:
    """'Floor 2, part 4': the game's own label for the climb's part."""
    if label := _text(tower.get("label")):
        return label
    floor, part = _int(tower.get("floor")) or 0, _int(tower.get("part")) or 0
    if floor and part:
        return f"Floor {floor}, part {part}"
    return f"Floor {floor}" if floor else "The tower"


def tower_boss_attempt(tower: Mapping[str, Any] | None) -> bool:
    """Whether a tower boss attempt is called or being fought (v0.9.8.3a).

    A restart would lose it: the countdown is a minute and the fight up to ten
    (`Tower.BossCountdownSeconds`, `Tower.BossTimeLimitSeconds`). A countdown
    counts with nobody on the floors yet, as players join during it.
    """
    if not isinstance(tower, Mapping):
        return False
    phase = tower.get("phase")
    if phase == "Countdown":
        return True
    return phase == "Fight" and (_int(tower.get("playersonfloors")) or 0) > 0


def tower_text(tower: Mapping[str, Any] | None) -> str | None:
    """The stream's tower climb for `!event`, or None when there's nothing to say."""
    if not isinstance(tower, Mapping):
        return None
    if tower.get("allcleared"):
        return "TOWER: every floor is cleared"
    phase = _text(tower.get("phase")) or ""
    if phase in ("", "Closed"):
        return None
    on_floors = _int(tower.get("playersonfloors")) or 0
    in_town = _int(tower.get("playersintown")) or 0
    boss = _boss(tower)
    kind = "Floor boss" if tower.get("isfloorboss") else "Boss"
    level = _int(boss.get("combatlevel")) or _int(tower.get("level"))
    parts = [f"TOWER: {tower_place(tower)}"]
    seconds_left = _float(tower.get("secondsleft")) or 0
    if phase in TOWER_BOSS_PHASES:
        if guardian := _guardian(_text(boss.get("name")), level):
            parts.append(f"{kind}: {guardian}")
        if phase == "Countdown":
            parts.append(f"Fight starts in {format_seconds(seconds_left)}")
        else:
            if health := guardian_health(tower):
                parts.append(f"{kind} HP: {health}")
            parts.append(f"Time left: {format_seconds(seconds_left)}")
        parts.append(f"Players: {on_floors:,}")
        return " – ".join(parts)
    if guardian := _guardian(_text(boss.get("name")), level):
        parts.append(f"Next {kind.lower()}: {guardian}")
    players = ", ".join(p for p in (
        f"{on_floors:,} on the floors" if on_floors else "",
        f"{in_town:,} in town" if in_town else "",
    ) if p)
    if players:
        parts.append(f"Players: {players}")
    sigils = _section(tower, "sigils")
    have, need = _int(sigils.get("have")) or 0, _int(sigils.get("need")) or 0
    if need and have < need:
        parts.append(f"Sigils: {have:,}/{need:,}")
    return " – ".join(parts)


def ravebridge_text(ravebridge: Mapping[str, Any] | None) -> str | None:
    """Ravebridge while it's on (v0.9.8.3a `ravebridge` table), else None."""
    if not isinstance(ravebridge, Mapping) or not ravebridge.get("active"):
        return None
    parts = ["RAVEBRIDGE"]
    if hero := _text(ravebridge.get("hero")):
        parts.append(f"Hero: {hero}")
    parts.append(f"Players: {_int(ravebridge.get('players')) or 0:,}")
    seconds_left = _float(ravebridge.get("secondsleft"))
    if seconds_left is not None and seconds_left >= 0:
        parts.append(f"Time left: {format_seconds(seconds_left)}")
    return " – ".join(parts)


# v0.9.8.4a `mangrove` table: the events on the banana island a restart would
# lose, as RFRestartTask names them. Both end by themselves (a pirate raid gives
# up after 7 minutes, an undug treasure after 3).
MANGROVE_PIRATES = "pirates"
MANGROVE_TREASURE = "treasure"


def mangrove_event(mangrove: Mapping[str, Any] | None) -> str:
    """MANGROVE_PIRATES or MANGROVE_TREASURE while one is on, else ""."""
    if _section(mangrove, "pirates").get("running"):
        return MANGROVE_PIRATES
    if _section(mangrove, "treasure").get("running"):
        return MANGROVE_TREASURE
    return ""


def bananas_text(mangrove: Mapping[str, Any] | None) -> str | None:
    """'812/1,000 (Abundant)': the banana pile, or None when the row has none."""
    if not isinstance(mangrove, Mapping):
        return None
    bananas = _int(mangrove.get("bananas"))
    if bananas is None:
        return None
    most = _int(mangrove.get("bananasmost"))
    text = f"{bananas:,}/{most:,}" if most else f"{bananas:,}"
    if mood := _text(mangrove.get("bananamood")):
        text += f" ({mood})"
    return text


def pirates_text(mangrove: Mapping[str, Any] | None) -> str | None:
    """A pirate raid on the banana island for `!event` (v0.9.8.4a), or None when none is on."""
    pirates = _section(mangrove, "pirates")
    if not pirates.get("running"):
        return None
    phase = _text(pirates.get("phase")) or ""
    wave = _int(pirates.get("wave")) or 0
    waves = _int(pirates.get("waves")) or 0
    seconds_left = format_seconds(_float(pirates.get("secondsleft")) or 0)
    if phase == "Coming":
        parts = [f"PIRATES: landing on the banana island in {seconds_left}"]
    elif phase == "Breather":
        # The wave held last; the next one comes when the clock runs out.
        parts = [f"PIRATES: wave {wave + 1}/{waves} in {seconds_left}" if waves else f"PIRATES: next wave in {seconds_left}"]
    else:
        parts = [f"PIRATES: wave {wave}/{waves}" if waves else "PIRATES"]
        parts.append(f"Pirates left: {_int(pirates.get('left')) or 0:,}")
    if kills := _int(pirates.get("kills")):
        parts.append(f"Fallen: {kills:,}")
    through = _int(pirates.get("through")) or 0
    to_lose = _int(pirates.get("throughtolose")) or 0
    if through or phase != "Coming":
        parts.append(f"Got through: {through:,}/{to_lose:,}" if to_lose else f"Got through: {through:,}")
    if hero := _text(pirates.get("hero")):
        parts.append(f"Hero: {hero}")
    if bananas := bananas_text(mangrove):
        parts.append(f"Bananas: {bananas}")
    return " – ".join(parts)


def treasure_text(mangrove: Mapping[str, Any] | None) -> str | None:
    """A treasure hunt on the banana island for `!event` (v0.9.8.4a), or None when none is on."""
    treasure = _section(mangrove, "treasure")
    if not treasure.get("running"):
        return None
    parts = ["TREASURE HUNT"]
    if finder := _text(treasure.get("finder")):
        parts.append(f"Map found by {finder}")
    diggers = _int(treasure.get("diggers")) or 0
    digging = _int(treasure.get("digging")) or 0
    parts.append(f"Diggers: {diggers:,}" + (f" ({digging:,} at the X)" if digging != diggers else ""))
    progress = max(0.0, min(1.0, _float(treasure.get("progress")) or 0.0))
    parts.append(f"Dug: {progress:.0%}")
    parts.append("!dig to help")
    return " – ".join(parts)


def mangrove_texts(mangrove: Mapping[str, Any] | None) -> list[str]:
    """What `!event` says about the banana island: its pirate raid and treasure hunt, if on."""
    return [t for t in (pirates_text(mangrove), treasure_text(mangrove)) if t]


def gate_rank_for_level(level: int) -> str:
    """Return the gate rank (E through S) for a combat or climb level.

    Matches `RavenNest.Combat.Gates.RankOf`.

    Args:
        level: Combat level or tower climb level.

    Returns:
        Single-letter gate rank: "E", "D", "C", "B", "A", or "S".
    """
    rank = "E"
    for floor, name in GATE_RANKS:
        if level >= floor:
            rank = name
    return rank


def tower_step_level(step: int) -> int:
    """Return the monster level for a tower climb step.

    Matches `RavenNest.Combat.Tower.Level`.

    Args:
        step: 1-based climb step.

    Returns:
        The monster level for that step, clamped between 1 and 999.
    """
    if step <= 10:
        return max(1, step * 10)
    if step <= 30:
        return 100 + 15 * (step - 10)
    if step >= 100:
        return 999
    left = (100 - step) / 70.0
    return int(round(999 - (999 - 400) * (left ** 1.75)))


def tower_gate_rank_cap(tower: Mapping[str, Any] | None) -> str | None:
    """Return the highest gate rank a town's tower climb allows, or None if unknown.

    Matches `RavenNest.Combat.Gates.Cap`.

    Args:
        tower: Row from the `tower` query table, or None.

    Returns:
        Single-letter gate rank cap, or None when tower data is unavailable.
    """
    if not isinstance(tower, Mapping):
        return None
    step = _int(tower.get("step"))
    steps = _int(tower.get("steps"))
    if step is not None and step > 0:
        climb_step = min(steps, step) if steps and steps > 0 else step
        return gate_rank_for_level(tower_step_level(climb_step))
    if tower.get("allcleared"):
        return "S"
    level = _int(tower.get("level"))
    if level is not None and level > 0:
        return gate_rank_for_level(level)
    return None


def gate_rank_capped(own_rank: str, cap_rank: str | None) -> tuple[str, bool]:
    """Apply a tower cap to a group's gate rank.

    Matches `RavenNest.Combat.Gates.Pick`.

    Args:
        own_rank: Gate rank from the group's average combat level.
        cap_rank: Gate rank cap from the tower climb, or None if unknown.

    Returns:
        A tuple of `(effective_rank, was_capped)`.
    """
    if cap_rank is None:
        return own_rank, False
    if _GATE_RANK_ORDER.get(cap_rank, 99) < _GATE_RANK_ORDER.get(own_rank, 0):
        return cap_rank, True
    return own_rank, False
