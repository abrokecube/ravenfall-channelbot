"""Chat votes for `!towerrushstop` and `!towerrestart` (bot/cogs/tower_vote.py).

The game's `!tower rush stop` and `!tower close` are votes among the players in
the tower, or act at once for the streamer and moderators. The bot takes both
over: any chatter starts a `VOTE_SECONDS` vote with their own yes, chat answers
`yes` or `no`, and more yes than no carries it out as the streamer. A loss or a
tie keeps that command from starting again in the town for
`FAIL_COOLDOWN_SECONDS`.

Times are `time.monotonic()`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from .config import TWITCH
from .identity import current_user_id

VOTE_SECONDS = 60
FAIL_COOLDOWN_SECONDS = 60


class TowerVoteKind(StrEnum):
    RUSH_STOP = "towerrushstop"
    RESTART = "towerrestart"


# What each vote is for, said in chat: "@x wants to {what}."
VOTE_ACTIONS = {
    TowerVoteKind.RUSH_STOP: "end the boss rush",
    TowerVoteKind.RESTART: "restart the tower (close it and open it again)",
}

_BALLOT = re.compile(r"^\s*(yes|no)\s*[.!]*\s*$", re.IGNORECASE)


def parse_ballot(text: str | None) -> bool | None:
    """A chat line that is a vote: True for `yes`, False for `no`, else None.

    Only the whole line counts, case aside, with trailing `.` or `!`.
    """
    match = _BALLOT.match(text or "")
    if match is None:
        return None
    return match.group(1).lower() == "yes"


@dataclass
class TowerVote:
    kind: TowerVoteKind
    # The chatter who started it, and their chat message (the game replies to it)
    starter_id: str
    starter_login: str
    message_id: str
    ends_at: float
    # Each voter's last vote, by user id, the latest one last
    votes: dict[str, bool] = field(default_factory=dict)
    starter_platform: str = TWITCH

    def __post_init__(self):
        self.votes.setdefault(self.starter_id, True)

    def cast(self, user_id: str, yes: bool) -> None:
        self.votes.pop(user_id, None)
        self.votes[user_id] = yes

    def tally(self) -> tuple[int, int]:
        """(yes, no)"""
        # A Kick voter found to be a Twitch one since has one vote, their last
        votes = {current_user_id(user_id): yes for user_id, yes in self.votes.items()}
        yes = sum(votes.values())
        return yes, len(votes) - yes

    def passed(self) -> bool:
        yes, no = self.tally()
        return yes > no

    def seconds_left(self, now: float) -> int:
        return max(0, round(self.ends_at - now))


@dataclass
class TowerVotes:
    """One town's open vote (at most one) and the commands cooling down after a lost vote."""

    vote: TowerVote | None = None
    cooldown_until: dict[TowerVoteKind, float] = field(default_factory=dict)

    def cooldown_left(self, kind: TowerVoteKind, now: float) -> float:
        return max(0.0, self.cooldown_until.get(kind, 0.0) - now)

    def open(self, kind: TowerVoteKind, starter_id: str, starter_login: str, message_id: str, now: float,
             platform: str = TWITCH) -> TowerVote:
        self.vote = TowerVote(
            kind, starter_id, starter_login, message_id, now + VOTE_SECONDS, starter_platform=platform,
        )
        return self.vote

    def close(self, now: float) -> TowerVote | None:
        """Ends the open vote and returns it, starting its command's cooldown when it didn't pass."""
        vote, self.vote = self.vote, None
        if vote is not None and not vote.passed():
            self.cooldown_until[vote.kind] = now + FAIL_COOLDOWN_SECONDS
        return vote
