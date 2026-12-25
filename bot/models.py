from __future__ import annotations
from typing import TypedDict, Dict, Literal, Union, NamedTuple, Optional, List, TYPE_CHECKING, NotRequired
from uuid import UUID
from enum import Enum
from dataclasses import dataclass

class TownBoost(NamedTuple):
    skill: str
    multiplier: float

def parse_boost(boost: str) -> tuple[str, float] | None:
    """Reads a village boost such as `Attack 50%` as (skill, percent). None if there isn't one."""
    parts = boost.split()
    if len(parts) < 2:
        return None
    return parts[0], float(parts[1].rstrip("%"))

class GameSession(TypedDict):
    authenticated: bool
    sessionstarted: bool
    twitchusername: str
    players: int
    gameversion: str
    secondssincestart: float

class GameMultiplier(TypedDict):
    eventname: str
    active: bool
    multiplier: float
    elapsed: float
    duration: float
    timeleft: float
    starttime: str
    endtime: str

class Boss(TypedDict):
    health: int
    maxhealth: int
    healthpercent: int
    combatlevel: int
    
class Dungeon(TypedDict):
    started: bool
    secondsuntilstart: int
    name: str
    room: int
    players: int
    playersalive: int
    enemies: int
    enemiesalive: int
    elapsed: float
    count: int
    boss: Boss

class Raid(TypedDict):
    started: bool
    players: int
    timeleft: float
    count: int
    boss: Boss
    
class PlayerStat(TypedDict):
    level: int
    currentvalue: int
    maxlevel: int
    experience: float

class Player(TypedDict):
    id: str
    name: str
    training: str
    taskargument: str
    island: str
    sailing: bool
    resting: bool
    restedtime: float
    inarena: bool
    induel: bool
    indungeon: bool
    inraid: bool
    coins: int
    commandidletime: float
    stats: Dict[Literal[
        "combatlevel", "attack", "defense", "strength", "health", "woodcutting",
        "fishing", "mining", "crafting", "cooking", "farming", "slayer", "magic", "ranged",
        "sailing", "healing", "gathering", "alchemy", "taming"
    ], Union[int, PlayerStat]]
    # v0.9.8.3a: where the character is, its title, clan and battle pet. Older
    # games have none of these.
    away: NotRequired[str]
    intower: NotRequired[bool]
    intowertown: NotRequired[bool]
    towerfloor: NotRequired[int]
    # v0.9.8.4a: the part of `towerfloor` the character is on, its step through
    # the whole tower, and the tower town it is in (its name and floor).
    towerpart: NotRequired[int]
    towerstep: NotRequired[int]
    towertown: NotRequired[str]
    towertownfloor: NotRequired[int]
    # v0.9.8.4a: what the character joins by itself: raids and dungeons left
    # (-1 for always, 0 for off), the tower and auto rest.
    autojoin: NotRequired[PlayerAutoJoin]
    inravebridge: NotRequired[bool]
    title: NotRequired[str]
    clan: NotRequired[str]
    pet: NotRequired[PlayerPet]
    pets: NotRequired[int]
    combat: NotRequired[PlayerCombat]

class PlayerAutoJoin(TypedDict):
    dungeon: int
    raid: int
    tower: bool
    rest: bool

class PlayerPet(TypedDict):
    name: str
    species: str
    level: int

class PlayerCombat(TypedDict):
    dps: float
    hps: float
    totaldamage: int
    totalhealing: int
    biggesthit: int
    biggestheal: int
    kills: int

class TowerInfo(TypedDict):
    """A row of the `tower` table (v0.9.8.3a): the stream's climb."""
    phase: str
    floor: int
    part: int
    step: int
    steps: int
    label: str
    name: str
    level: int
    isfloorboss: bool
    allcleared: bool
    secondsleft: float
    playersonfloors: int
    playersintown: int
    town: str
    # name, health, maxhealth, healthpercent (0 to 1), combatlevel: the boss being fought
    boss: Dict[str, Union[str, int, float]]

class MangrovePirates(TypedDict):
    """The `pirates.*` columns of the `mangrove` table: a pirate raid on the banana pile."""
    running: bool
    phase: str  # Coming, Fighting, Breather; "" when none is running
    wave: int  # the wave being fought, or the last one held during a Breather
    waves: int
    left: int  # pirates alive and still to come ashore in this wave
    kills: int
    through: int  # pirates that reached the pile
    throughtolose: int
    secondsleft: float  # until they land (Coming) or the next wave (Breather)
    hero: str

class MangroveTreasure(TypedDict):
    """The `treasure.*` columns of the `mangrove` table: a treasure hunt (!dig)."""
    running: bool
    finder: str
    diggers: int
    digging: int  # diggers at the X now
    progress: float  # 0 to 1

class MangroveInfo(TypedDict):
    """The row of the `mangrove` table (v0.9.8.4a): the banana island."""
    bananas: int
    bananasmost: int
    bananamood: str  # Insufficient, Barely, Sufficient, Abundant
    pirates: MangrovePirates
    treasure: MangroveTreasure

class Village(TypedDict):
    name: str
    level: int
    tier: int
    boost: str

class FerryCaptain(TypedDict):
    name: str
    sailinglevel: int

class FerryBoost(TypedDict):
    isactive: bool
    remainingtime: float

class Ferry(TypedDict):
    destination: str
    boost: FerryBoost
    players: int
    captain: FerryCaptain

class Sender(TypedDict):
    Id: UUID
    CharacterId: UUID
    Username: str
    DisplayName: str
    Color: str
    Platform: str
    PlatformId: str
    IsBroadcaster: bool
    IsModerator: bool
    IsSubscriber: bool
    IsVip: bool
    IsGameAdministrator: bool
    IsGameModerator: bool
    SubTier: int
    Identifier: str

class RavenBotMessage(TypedDict):
    """Represents a message from RavenBot with its metadata."""
    Identifier: str
    Sender: Sender
    Content: str
    CorrelationId: UUID


class Recipient(TypedDict):
    """Represents the recipient information in a Ravenfall message."""
    UserId: UUID
    CharacterId: UUID
    Platform: str
    PlatformId: str
    PlatformUserName: str


class RavenfallMessage(TypedDict):
    """Represents a message received from Ravenfall."""
    Identifier: str  # e.g., "message"
    Recipent: Recipient
    Format: str  # Format string for the message
    Args: List[str]  # Arguments to be inserted into the format string
    Tags: List[str]  # Any tags associated with the message
    Category: str  # Message category (if any)
    CorrelationId: UUID  # For tracking the message

class RFChannelEvent(Enum):
    NONE = 0
    DUNGEON = 1
    RAID = 2

class RFChannelSubEvent(Enum):
    NONE = 0
    DUNGEON_PREPARE = 1
    DUNGEON_READY = 2
    DUNGEON_STARTED = 3
    DUNGEON_BOSS = 4
    RAID = 5

class RFMiddlemanMessage(TypedDict):
    source: str
    clientAddr: str
    serverAddr: str
    connectionId: str
    timestamp: str
    message: RavenfallMessage | RavenBotMessage
    
class ScrollType(Enum):
    NONE = 0
    RAID = 1
    DUNGEON = 2

@dataclass
class QueuedScroll:
    scroll: ScrollType
    reward_id: str | None
    reward_redemption_id: str | None
    user_id: str
    credits_spent: int
    platform: str = "twitch"  # where the reward was redeemed
    