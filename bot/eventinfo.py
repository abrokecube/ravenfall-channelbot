"""What the bot knows about a town's v0.9.8 gate (dungeon) or break (raid).

The game's query tables don't describe gates or breaks: their boss columns
read 0 (they look at the old dungeon and raid bosses), and there are no columns
for a gate's rank, goal or wave or a break's stage or island. The game's own
announcements say all of that, so the bot keeps what they say here and builds
the event text from it together with the `dungeon` and `raid` query rows.

`EventInfo.update()` takes each game message by its `definitions.yaml` key and
its named arguments. The text builders fall back to the query alone when the
bot missed the announcements (it was restarted during the event).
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
        return self.gate is not None or GATE_NAME_MARK in ((dungeon or {}).get("name") or "").lower()

    def is_break(self, raid: Raid | None) -> bool:
        # A break's guardian is not in the boss columns, which read 0.
        return self.brk is not None or bool(raid and not raid["boss"]["maxhealth"])


def _guardian(name: str | None, level: int | None) -> str | None:
    if not name:
        return None
    return f"{name} (lvl {level:,})" if level else name


def gate_name(gate: GateInfo | None, dungeon: Dungeon) -> str:
    return (gate.name if gate else None) or dungeon.get("name") or "A gate"


def gate_waiting_text(gate: GateInfo | None, dungeon: Dungeon) -> str:
    """A gate that is open and waiting for players."""
    name = gate_name(gate, dungeon)
    if gate and gate.floor:
        name += f" (floor {gate.floor:,})"
    parts = [f"GATE: {name} starting in {format_seconds(dungeon['secondsuntilstart'])}"]
    if gate and gate.goal:
        parts.append(_capitalize(gate.goal))
    if gate and (guardian := _guardian(gate.guardian, gate.guardian_level)):
        parts.append(f"Guardian: {guardian}")
    parts.append(f"Players: {dungeon['players']:,}")
    return " – ".join(parts)


def gate_progress(gate: GateInfo | None) -> str | None:
    if gate is None:
        return None
    if gate.guardian_phase:
        return f"Guardian: {gate.guardian}" if gate.guardian else "Guardian"
    if gate.wave and gate.waves:
        return f"Wave {gate.wave}/{gate.waves}"
    if gate.goal_kind and gate.goal_kind != GOAL_WAVES:
        return "Clearing the way"
    return None


def gate_goal_state(gate: GateInfo | None, elapsed: float) -> str | None:
    if gate is None:
        return None
    if gate.goal_kind == GOAL_RACE:
        if gate.race_result == "won":
            return "Race: won"
        if gate.race_result == "lost":
            return "Race: lost"
        if gate.race_seconds:
            left = gate.race_seconds - elapsed
            return f"Race: {format_seconds(max(0, left))} left" if left > 0 else "Race: lost"
    elif gate.goal_kind == GOAL_VAULT and gate.vault_open:
        return "Vault: open"
    elif gate.escort_state:
        who = gate.escort_name or "the villager"
        return f"Escort: {who} {gate.escort_state}"
    return None


def gate_running_text(gate: GateInfo | None, dungeon: Dungeon, time_limit: int) -> str:
    """A gate the players are in."""
    elapsed = dungeon["elapsed"]
    parts = [f"GATE: {gate_name(gate, dungeon)}"]
    if progress := gate_progress(gate):
        parts.append(progress)
    if goal_state := gate_goal_state(gate, elapsed):
        parts.append(goal_state)
    # The query's enemy total counts the guardian, its alive count does not,
    # and in a waves gate the total changes each wave: only the alive count
    # means something.
    parts.append(f"Enemies: {dungeon['enemiesalive']:,}")
    parts.append(f"Players: {dungeon['playersalive']:,}/{dungeon['players']:,}")
    parts.append(f"Elapsed time: {format_seconds(elapsed)}")
    if gate and gate.red:
        parts.append(f"Time left: {format_seconds(max(0, RED_GATE_SECONDS - elapsed))}")
    else:
        parts.append(f"Time limit: {format_seconds(time_limit)}")
    return " – ".join(parts)


def gate_start_notification(gate: GateInfo | None, dungeon: Dungeon) -> str:
    parts = [f"GATE – {gate_name(gate, dungeon)}"]
    if gate and (guardian := _guardian(gate.guardian, gate.guardian_level)):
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
    if gate and gate.guardian:
        level = f", level {gate.guardian_level:,}" if gate.guardian_level else ""
        msg += f" Guardian: {gate.guardian}{level}."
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


def break_running_text(brk: BreakInfo | None, raid: Raid) -> str:
    title = _break_title(brk)
    parts = [f"BREAK: {title}" if title else "BREAK"]
    if brk:
        parts.append(f"Stage {brk.stage}")
    parts.append(f"Players: {raid['players']:,}")
    parts.append(f"Time left: {format_seconds(raid['timeleft'])}")
    return " – ".join(parts)


def break_start_notification(brk: BreakInfo | None, raid: Raid) -> str:
    title = _break_title(brk) or "a break is loose"
    return f"BREAK – {title} – {utils.pl2(raid['players'], 'player has', 'players have')} joined"


def break_available_message(brk: BreakInfo | None, raid: Raid) -> str:
    """For towns whose RavenBot announcements are muted."""
    if brk and brk.name:
        level = f" (level {brk.guardian_level:,})" if brk.guardian_level else ""
        where = f" on {brk.island}" if brk.island else ""
        msg = f"{brk.name}{level} has broken out{where}! Type !raid to fight it."
    else:
        msg = "A break has started! Type !raid to fight it."
    if raid["players"]:
        msg += f" {utils.pl2(raid['players'], 'player has', 'players have')} joined."
    return msg
