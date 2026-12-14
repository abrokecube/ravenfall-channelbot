"""When a town's loading freezes call for a restart.

The game stops answering while it loads a gate or a tower floor, which in a
v0.9.8.4a boss rush is every minute or two, and those freezes grow the longer
the game runs: on abrokecube in December 2026 the typical one was 11 to 16 s
just after a start, 25 s after 6 to 8 hours and 40 s after a day.

`TownQuery` measures each freeze (`recent_freezes`). Once a game has run for
`MIN_UPTIME_S`, `RFChannel.auto_restart_routine` restarts it
(`RestartReason.LONG_FREEZES`) when the median of its last `FREEZE_COUNT`
freezes in `FREEZE_WINDOW_S` reaches the town's `freeze_restart_seconds`. The
median, so one long hitch, or a stall of the whole host, doesn't count.

A restart waits for tower bosses, and the bosses of a boss rush don't stop, so
while that restart is pending the bot ends the rush with `!tower rush stop` in
chat from its own account (a moderator's, which the game obeys at once), and
refuses new rushes (`RFChannel.refuses_tower_rush`). `RushStops` keeps count.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Sequence

# A town's `freeze_restart_seconds` unless channels.json says otherwise; 0 turns it off.
DEFAULT_THRESHOLD_S = 25
# How long a game must have run before its freezes can restart it.
MIN_UPTIME_S = 3 * 3600 + 10 * 60
# The median of this many of the last freezes, all from the last `FREEZE_WINDOW_S`.
FREEZE_COUNT = 5
FREEZE_WINDOW_S = 15 * 60

# How long the bot waits for a rush to end before it sends `!tower rush stop` again, and how often it tries.
RUSH_STOP_RETRY_S = 60
RUSH_STOP_TRIES = 3
# The game's replies to a `!tower rush stop` it counted as a vote, sent to whoever said it.
RUSH_STOP_VOTE_KEYS = frozenset(("tower_rush_stop_vote", "tower_enter_to_vote"))


def typical_freeze(freezes: Sequence[float], count: int = FREEZE_COUNT) -> float | None:
    """The median of the last `count` of `freezes` (seconds, oldest first), or None if there are fewer."""
    if count <= 0 or len(freezes) < count:
        return None
    return statistics.median(freezes[-count:])


def long_freezes(freezes: Sequence[float], threshold: float, count: int = FREEZE_COUNT) -> float | None:
    """The typical freeze (`typical_freeze`) when it reaches `threshold` seconds, else None.

    A `threshold` of 0 or less turns it off.
    """
    if threshold <= 0:
        return None
    typical = typical_freeze(freezes, count)
    return typical if typical is not None and typical >= threshold else None


@dataclass
class RushStops:
    """The `!tower rush stop`s the bot sent for one restart over long freezes.

    Times are `time.monotonic()`.
    """

    # The typical freeze that called for the restart, in seconds, for chat
    freeze_s: float = 0.0
    tries: int = 0
    last_at: float | None = None
    # Whether chat has been told why
    explained: bool = False
    # The game only counted the stop as a vote: the bot isn't a moderator there
    refused: bool = False
    # Whether running out of tries has been logged
    reported: bool = False

    def due(self, now: float) -> bool:
        """Whether to send a stop now, while a rush runs."""
        if self.refused or self.tries >= RUSH_STOP_TRIES:
            return False
        return self.last_at is None or now - self.last_at >= RUSH_STOP_RETRY_S

    def sent(self, now: float) -> None:
        self.tries += 1
        self.last_at = now
        self.explained = True

    def used_up(self, now: float) -> bool:
        """True once, when every try is spent and the rush still runs a retry's wait after the last."""
        if self.reported or self.refused or self.tries < RUSH_STOP_TRIES or self.last_at is None:
            return False
        if now - self.last_at < RUSH_STOP_RETRY_S:
            return False
        self.reported = True
        return True

    def new_rush(self) -> None:
        """A rush started anyway (a vote that passed on its own): it gets its own tries."""
        self.tries = 0
        self.last_at = None
        self.reported = False
