from __future__ import annotations

from typing import Optional, Dict, Any, List, Tuple, TYPE_CHECKING, Literal, Awaitable, Callable, Coroutine, Iterable, Mapping
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession
from twitchAPI.chat import Chat, ChatMessage
from twitchAPI.twitch import Twitch
from ravenpy import RavenNest, experience_for_level

from datetime import timedelta, timezone

from .models import (
    Player, Village, Dungeon, Raid, GameMultiplier, GameSession, Ferry,
    RavenBotMessage, RavenfallMessage, TownBoost, RFChannelEvent, RFChannelSubEvent,
    ScrollType, QueuedScroll, TowerInfo, MangroveInfo, parse_boost
)
from .chatmessage import TownMessage
from .chatplayer import character_owners, players_of
from .kick.connection import KickConnection
from .kick.messages import IncomingMessage
from .kick.sending import SendResult, SendStatus
from .messagewaiter import MessageWaiter, RavenBotMessageWaiter, RavenfallMessageWaiter
from .townlink import TownLink
from .ravenfallrestarttask import RFRestartTask, RestartReason, WARNING_MSG_TIMES
from .ravenfallupdater import version_at_least
from .cooldown import Cooldown, CooldownBucket
from .multichat_command import send_multichat_command
from .helpers.actions import ActionResult, ScrollKind, ScrollOutcome, ScrollResult, multichat_scroll_use
from .helpers.registry import StockUnknown
from .identity import NO_ACCOUNT, Identities, KickId, current_user_id, is_bot, kick_id_of
from .messageprocessor import RavenMessage, MessageMetadata
from .ravenfallloc import RavenfallLocalization, TranslatedString, decode_obscured, round_skill_bonuses, FSTRINGS
from .chatbursts import ChatBursts, BurstEntry, NAME_ARGS, ARRIVALS, DROPS
from . import lootlog
from .lootlog import ANNOUNCEMENT_SOURCES, ONE_PLAYER_KEYS, LootRecorder
from . import autojoinrefund
from .autojoinrefund import AutoJoinTracker
from .ravenbotfallback import RavenBotChatFallback
from .ravenfall import Character as GameCharacter
from . import eventinfo
from . import freezewatch
from .eventinfo import EventInfo, EVENT_INFO_KEYS
from .questexp import QUEST_EXP_KEYS, EXP_PERCENT_ARG, find_reward_exp, exp_percent, no_exp_key, without_exp_percent
from .message_templates import RavenBotTemplates
from .message_builders import SenderBuilder
from .streamquests import (
    DUNGEON,
    LEVELS,
    QUEST_END_KEYS,
    QUEST_STATUS_KEY,
    RAID,
    SCROLL_USE_KEYS,
    SCROLL_USE_WINDOW_SECONDS,
    RunningQuest,
    StreamQuestOffer,
    TownActivity,
    Bounty,
    describe_offers,
    describe_running,
    faster_offer,
    natural_wait_minutes,
    parse_bounties,
    parse_offers,
    parse_running,
    parse_running_row,
    pick_offer,
)
from .streamquests import logger as quest_logger
from .exceptions import OutOfStockError
from .commands.events import KickRedemptionEvent, TwitchRedemptionEvent
from .commands.enums import TwitchCustomRewardRedemptionStatus
from .commands.middlewares import filter_text
from bot import middleman
from .clients.query import QueryClient
from .clients.townquery import TownQuery, normalize_query
from .config import BOT, KICK, MULTICHAT, PLATFORMS, TWITCH, ChannelConfig, get_settings
from .prometheus import get_prometheus_instant
from database.session import get_async_session
from database.models import AutoRaidStatus, Character, User
import database.utils as db_utils
from database import kick_rewards
from sqlalchemy import select

if TYPE_CHECKING:
    from .ravenfallmanager import RFChannelManager

from utils.routines import routine
from utils.format_time import format_seconds, TimeSize
from utils.backup_file_with_date import backup_file_with_date_async
from utils.runshell import list_box_processes, restart_process, start_process, stop_process, runshell, runshell_detached
from utils.strutils import split_by_utf16_bytes
from utils import utils

import asyncio
import concurrent.futures
import re
import time
import logging
import json
from collections import defaultdict, deque

# Configure logger for this module
logger = logging.getLogger(__name__)

MAX_RETRIES = 3  # Maximum number of restart attempts before giving up
RETRY_WINDOW = 3 * 60  # Number of seconds to wait before resetting attempt counter
GAME_SILENCE_RESTART_SECONDS = 2 * 60  # Restart a town whose session query has failed for this long
GAME_PROCESS = "Ravenfall.exe"
# A game with a window is asked to close, which saves its players, and killed if it takes longer than this
GAME_CLOSE_TIMEOUT = 30
RAVENBOT_PROCESS = "RavenBot.exe"
MAX_DUNGEON_LENGTH = 15 * 60
# Seconds the last answered event is kept while the game doesn't answer the
# event queries. It freezes for a few seconds whenever it fills a gate's wave,
# and an unanswered query says nothing about the event.
EVENT_UNKNOWN_GRACE_SECONDS = 60
DUNGEON_SUB_EVENTS = (
    RFChannelSubEvent.DUNGEON_PREPARE,
    RFChannelSubEvent.DUNGEON_READY,
    RFChannelSubEvent.DUNGEON_STARTED,
    RFChannelSubEvent.DUNGEON_BOSS,
)
# RavenBot's !big and !small. A named player is scaled for any chatter, not
# just moderators (see process_ravenbot_message).
SCALE_COMMANDS = ("big", "small")
# The islands RavenBot lets a VIP !show (ObserveCommandProcessor.IsIsland).
RAVENBOT_SHOW_ISLANDS = frozenset(("home", "away", "ironhill", "heim", "kyo", "atria", "eldara"))
SCALE_COMMAND_TTL = 30  # Seconds a !big/!small chat message is remembered
SCALE_CHAT_WAIT = 1.5  # Seconds RavenBot's scale message waits for its chat message
CLAN_SUGGEST_DELAY = 2  # Seconds after a failed !clan join before suggesting the town's clan
INSPECT_FIRST_WAIT = 3  # Seconds an !inspect waits for the game before checking the player is in town
INSPECT_MAX_WAIT = 180  # Seconds an !inspect waits for a hung game (gate or break preparation)
INSPECT_GRACE = 1  # Seconds an !inspect still waits after a query says the player isn't in town
CHAT_COMMAND_WAIT = 10  # Seconds a command kept from the game may take to show up in Kick chat
# Seconds to wait for the game's answer to a command that may get none
COMMAND_ANSWER_WAIT = 5
# Seconds a message still goes out through the hosted RavenBot when the bot can't post it on Kick:
# after it last kept something from RavenBot to say it itself. A burst of drops is held for two minutes
KICK_OWED_SECONDS = 150
KICK_HANDOVER_SECONDS = 30  # A message Kick didn't take is too old for that after this
MAX_SCROLL_QUEUE_FAILURES = 5  # Consecutive failed scroll uses before the whole queue is refunded
# Seconds a queued scroll waits for its raid or dungeon. A game that loads a
# dungeon answers no queries and sends its reply late, so while it hasn't
# answered a query since the scroll was sent the wait goes on up to the max.
SCROLL_USE_WAIT = 10
SCROLL_USE_MAX_WAIT = 90
SCROLL_USE_HOLD = 30  # Seconds the queue waits for the queries to show a scroll the game said it used
# In towns whose helpers the bot commands: seconds before a scroll that couldn't be used is tried
# again (most refusals come at once, and `MAX_SCROLL_QUEUE_FAILURES` of them refund the queue),
# and in which the game's message about a scroll is the one `HelperActions` has counted already
SCROLL_BLOCKED_HOLD = 30
SCROLL_COUNTED_SECONDS = 5
# How long a restart waits for a helper to leave and, once it's over, to come back. What isn't
# done by then goes on by itself.
HELPER_LEAVE_WAIT = 15
HELPERS_BACK_WAIT = 60
ASK_MULTIPLIER_WAIT = 5

_background: set[asyncio.Task] = set()
_helper_tasks: set[asyncio.Task] = set()  # keeps those that go on from being collected

STREAM_QUEST_LEVEL_WINDOW_SECONDS = 60 * 60
STREAM_QUEST_CHECK_SECONDS = 60
STREAM_QUEST_END_DELAY_SECONDS = 1

# How often the routines poll the game. Every query costs the game's main thread
# (see bot/clients/townquery.py), and a few seconds' delay changes nothing here.
EVENTS_POLL_SECONDS = 2
MULTIPLIER_POLL_SECONDS = 10
LOGIN_POLL_SECONDS = 2  # between session queries while a restarted game logs in

# The game opens a raid or dungeon with only its scroll user in it, then charges
# the auto joiners in one RavenNest call and only then adds them and announces it
# (RaidManager.AutoJoinPlayers), so an "available" notification waits for that
# announcement before it counts players. With no auto joiners none comes.
AUTOJOIN_ANNOUNCE_WAIT = 8.0
# An announcement this long before the event was seen still belongs to it
AUTOJOIN_ANNOUNCE_WINDOW = 15.0
# Messages that end the game's auto join step for a raid or a dungeon
AUTOJOIN_DONE_KEYS = {
    **autojoinrefund.NAMES_KEYS,
    **autojoinrefund.COUNT_KEYS,
    **autojoinrefund.ONE_PLAYER_KEYS,
    "raid_auto_join_failed": autojoinrefund.RAID,
    "autojoin_raid_failed_names": autojoinrefund.RAID,
    "autojoin_raid_failed_count": autojoinrefund.RAID,
    "dungeon_auto_join_failed": autojoinrefund.DUNGEON,
    "dungeon_auto_join_failed_players": autojoinrefund.DUNGEON,
    "autojoin_dungeon_failed_count": autojoinrefund.DUNGEON,
}


def _player_rows(chars: Any) -> List[Player] | None:
    """A `players` answer as a list: the game sends {} for no players, a bare object for one, a string for a bad query."""
    if isinstance(chars, dict):
        return [chars] if chars else []
    if isinstance(chars, list):
        return chars
    return None


# Seconds a restart countdown waits for the `mangrove` row at most.
MANGROVE_EVENT_TIMEOUT = 5.0

_PLAYER_BY_NAME = re.compile(r"select \* from players where name = '([^']*)'", re.IGNORECASE)

# Command timeout values in seconds for monitored commands
COMMAND_TIMEOUTS = {
    'coins': 5, 'count': 5, 'damage': 5, 'dmg': 5, 'dps': 5, 'effects': 5, 'ferry': 5, 'items': 5,
    'multiplier': 5, 'online': 5, 'res': 5, 'resources': 5, 'rested': 5, 'status': 5, 'stats': 5,
    'town': 5, 'townres': 5, 'training': 5, 'value': 5, 'version': 5, 'village': 5, 'villagers': 5, 'where': 5,
    
    'consume': 15, 'disenchant': 20, 'drink': 15, 'eat': 15, 'enchant': 20,
    'gift': 15, 'join': 60, 'leave': 10, 'scrolls': 15,
}



class RFChannel:
    """
    Represents a Ravenfall channel with its configuration and state.
    
    Args:
        config: The town's channels.json entry, with these keys:
            - channel_id (str): Unique channel identifier
            - channel_name (str): Name of the channel
            - rf_query_url (str): Base URL for Ravenfall API
            - ravenbot_prefix (str | list | tuple, optional): Command prefix. Defaults to '!'
            - custom_town_msg (str, optional): Custom town message. Defaults to ''
            - welcome_message (str, optional): Welcome message. Defaults to ''
            - auto_restart (bool, optional): Whether to auto-restart. Defaults to False
            - event_notifications (bool, optional): Whether to send event notifications. Defaults to False
            - auto_end_ravebridge (bool, optional): Whether to end Ravebridge as soon as it starts. Defaults to True
            - auto_stream_quests (bool, optional): Whether to start stream quests. Defaults to True
            - restart_period (int, optional): Restart period in seconds. Defaults to 3600
            - sandboxie_box (str, optional): Sandboxie box name. Defaults to ''
            - ravenfall_start_script (str, optional): Path to Ravenfall start script. Defaults to ''
            - clan_name (str, optional): The clan a failed !clan join points to. Defaults to 'hexahedrons'
            - autojoin_refunds (bool, optional): Whether to refund auto join costs. Defaults to False
            - autojoin_refund_daily_limit (int, optional): Most refund coins paid out per 24 hours, 0 for no limit
            - platforms (list, optional): Where the town streams, "twitch" and "kick". Defaults to ["twitch"]
            - ravenbot (str, optional): "local" for our RavenBot.exe, "hosted" for the official one. Defaults to 'local'
            - middleman_url (str, optional): The API of the town's middleman. Defaults to MIDDLEMAN_URL
            - helper_commands (str, optional): "multichat" or "bot", who sends the helpers' commands. Defaults to 'multichat'
    """

    # Whether the queue is waiting because the scroll stock isn't known, to log it once
    scroll_stock_unknown: bool = False
    # Whether it's waiting because the helpers with a scroll aren't in the game, to say it once
    scroll_helpers_absent: bool = False
    middleman_connection_id: str = ""
    # MULTICHAT or BOT (bot/config.py): who sends the helper accounts' commands here
    helper_commands: str = MULTICHAT
    # The stream's tower climb, a row of the `tower` table (v0.9.8.3a), read
    # with the dungeon and raid each second. None on older games.
    tower: TowerInfo | None = None
    # Whether the game has the v0.9.8.3a query tables (tower, streamquest,
    # bounties, ravebridge, ...). Older games answer them with an error, which
    # would be logged each time.
    has_new_query_tables: bool = False
    # The game version the town last reported in its `session` row ("0.9.8.4a"),
    # None until it has answered.
    game_version: str | None = None
    # time.monotonic() until which what the bot can't post on Kick goes out through RavenBot
    kick_owed_until: float = float("-inf")

    @property
    def event_info(self) -> EventInfo:
        """The current gate and break, from the game's announcements (made on first use)."""
        info = self.__dict__.get("_event_info")
        if info is None:
            info = self._event_info = EventInfo()
        return info

    @property
    def link(self) -> TownLink:
        """The town's game and RavenBot, as the middleman knows them."""
        link = self.__dict__.get("_link")
        return link if link is not None else TownLink(self.middleman_connection_id)

    @property
    def on_twitch(self) -> bool:
        """Whether the town is set up to stream on Twitch. Its chat may still be out of reach: see `has_chat`."""
        return self.link.on_twitch

    @property
    def chat(self) -> Chat | None:
        """The bot's Twitch chat, None while it isn't connected (bot/twitchconnection.py)."""
        return self.manager.chat

    @property
    def twitch(self) -> Twitch | None:
        """The channel's own Twitch login, for its redeems. None without one."""
        return self.manager.twitches.get(self.channel_id)

    @property
    def has_chat(self) -> bool:
        """Whether the bot can read and write the town's chat right now, on any of its platforms.

        It can change at any time. While it's False nothing may wait for chat, and no
        message may be kept from the game or RavenBot for the bot to answer itself.
        Before keeping one back ask `answers_for_ravenbot`: a town can have two chats.
        """
        return any(self.can_chat_on(platform) for platform in self.link.platforms)

    @property
    def kick(self) -> KickConnection | None:
        """The bot's Kick connection, for a town on Kick. None while there is none."""
        found = getattr(self.manager, "kick", None)
        return found if self.on_kick and isinstance(found, KickConnection) else None

    def can_chat_on(self, platform: str) -> bool:
        """`has_chat` for one platform's chat."""
        if platform == KICK:
            return self.kick is not None and self.kick.can_chat(self.channel_id)
        chat = self.chat if self.on_twitch else None
        # Twitch can refuse the bot's messages and stay connected (a suspended channel, a ban)
        refusals = getattr(self.manager, "chat_refusals", None)
        if refusals is not None and refusals.refuses(self.channel_name):
            return False
        return (
            chat is not None and chat.is_ready and chat.is_connected()
            and chat.is_in_room(self.channel_name)
        )

    def answers_for_ravenbot(self, platform: str) -> bool:
        """Whether the bot can say something in RavenBot's place, so that a message for or from it may be kept back.

        Args:
            platform: Whose chat it's for, as the game and RavenBot name it. "system" is all of the
                chats RavenBot writes in, and the bot has to reach each of them.
        """
        platform = (platform or "").lower()
        if platform == "system":
            wanted = self.link.platforms if self.link.hosted or not self.on_twitch else (TWITCH,)
        elif platform in PLATFORMS:
            wanted = (platform,)
        else:  # RavenBot names no platform for some senders
            wanted = (TWITCH,) if self.on_twitch else self.link.platforms
        if not all(self.can_chat_on(p) for p in wanted):
            return False
        if KICK in wanted:
            self.kick_owed_until = time.monotonic() + KICK_OWED_SECONDS
        return True

    @property
    def on_kick(self) -> bool:
        """Whether the town streams on Kick."""
        return self.link.on_kick

    @property
    def identities(self) -> Identities | None:
        """Who Kick users are (bot/identity.py). None in tests without a real manager."""
        found = getattr(self.manager, "identities", None)
        return found if isinstance(found, Identities) else None

    @property
    def platform_senders(self) -> dict[str, dict]:
        """By lowercase username, the last sender data seen of each Kick chatter."""
        return self.__dict__.setdefault("_platform_senders", {})

    def __init__(
        self,
        config: ChannelConfig,
        manager: RFChannelManager,
    ):
        self.ravennest: RavenNest = manager.rfapi
        self.manager: RFChannelManager = manager

        # Required fields
        self.channel_id: str = config.channel_id
        self.channel_name: str = config.channel_name.lower()
        self.rf_query_url: str = config.rf_query_url
        self.query_client = QueryClient(self.rf_query_url)
        
        # Optional fields with defaults
        self.ravenbot_prefixes: tuple = config.ravenbot_prefixes
        self.custom_town_msg: str = config.custom_town_msg
        self.welcome_message: str = config.welcome_message
        self.auto_restart: bool = config.auto_restart
        self.event_notifications: bool = config.event_notifications
        self.auto_end_ravebridge: bool = config.auto_end_ravebridge
        self.auto_stream_quests: bool = config.auto_stream_quests
        self.restart_period: int = config.restart_period
        self.sandboxie_box: str = config.sandboxie_box
        self.ravenfall_start_script: str = config.ravenfall_start_script
        self.middleman_connection_id: str = config.middleman_connection_id
        self._link = TownLink.from_config(config)
        self.kick_user_id: str = config.kick_user_id
        self.helper_commands = config.helper_commands
        self.ravenfall_loc_strings_path: str | None = config.ravenfall_loc_strings_path
        self.auto_restore_raids: bool = config.auto_restore_raids
        self.restart_timeout: int = config.restart_timeout
        self.town_level_notifications: bool = config.town_level_notifications
        self.clan_name: str = config.clan_name
        self.autojoin_refunds: bool = config.autojoin_refunds
        self.autojoin_refund_daily_limit: int = config.autojoin_refund_daily_limit
        self.freeze_restart_seconds: int = config.freeze_restart_seconds
        # The !tower rush stops sent for the pending restart over long freezes
        self.rush_stops: freezewatch.RushStops = freezewatch.RushStops()

        # Correlation ids of observes and !big/!small aimed at a name, whose not_playing reply is wrong
        self.named_observes: deque[str] = deque(maxlen=50)
        # Correlation ids of !where (island_info), whose busy_in_tower reply the bot answers itself
        self.island_info_requests: deque[str] = deque(maxlen=50)
        # !big/!small chat messages by message ID (RavenBot's CorrelationId):
        # (time seen, the named player or None). See scale_target().
        self.scale_commands: dict[str, tuple[float, str | None]] = {}

        # Sends the game messages RavenBot drops at its chat limit. It needs RavenBot's own account to tell its messages apart
        self.ravenbot_fallback: RavenBotChatFallback | None = None
        settings = get_settings()
        # The hosted RavenBot queues what it can't post yet, so it drops nothing
        if config.resend_dropped_ravenbot_messages and self.on_twitch and not self.link.hosted:
            if not settings.ravenbot_user_id or settings.ravenbot_user_id == settings.bot_user_id:
                logger.warning(
                    f"[{self.channel_name}] Not resending dropped RavenBot messages: "
                    "RAVENBOT_USER_ID is unset or the same as BOT_USER_ID"
                )
            else:
                self.ravenbot_fallback = RavenBotChatFallback(
                    self.send_fallback_chat, self.ravenbot_prefixes, name=self.channel_name
                )

        self.raid: Raid | None = None
        self.dungeon: Dungeon | None = None
        self.multiplier: GameMultiplier | None = None
        self.event_text: str = "No active event."
        self.event: RFChannelEvent = RFChannelEvent.NONE
        self.sub_event: RFChannelSubEvent = RFChannelSubEvent.NONE
        self.town_level: int = 0

        # Message waiters
        self.twitch_message_waiter: MessageWaiter = MessageWaiter()
        self.ravenbot_waiter: RavenBotMessageWaiter = RavenBotMessageWaiter()
        self.ravenfall_waiter: RavenfallMessageWaiter = RavenfallMessageWaiter()
        # Plain callbacks for every game message. They must not block: see bot/cogs/exchange.py
        self.ravenfall_message_listeners: List[Callable[[RavenfallMessage], None]] = []
        
        self.rfloc = RavenfallLocalization('data/definitions.yaml', self.ravenfall_loc_strings_path)

        self.max_dungeon_hp: int = 0
        self.current_mult: float | None = None

        self.global_restart_lock: asyncio.Lock = manager.global_restart_lock
        self.channel_restart_lock: asyncio.Lock = asyncio.Lock()
        self.channel_post_restart_lock: asyncio.Lock = asyncio.Lock()
        self.monitoring_paused = False

        self.restart_task: RFRestartTask | None = None
        
        # Monitoring state
        self.monitoring_paused = config.pause_monitoring
        self.is_monitoring = False  # Whether we're currently monitoring a command
        self.current_monitor = None  # Current monitor info if monitoring
        self.ravenbot_restart_attempts = {'count': 0, 'last_attempt': 0}  # Track restart attempts
        self.last_game_answer = time.time()  # Last successful session query, or the end of a restart
        self.checked_ravenbot = False  # whether start_ravenbot_if_down ran since the bot started
        self.ravenfall_restart_attempts = 0
        self.restart_future = None  # Current restart future if any

        self.cooldowns: Cooldown = Cooldown()

        self.middleman_connection_status: middleman.ConnectionStatus = middleman.ConnectionStatus()
        
        # The loot log (bot/lootlog.py): drop bursts and one-player loot messages
        # The kind of the last dungeon, gate, break or classic raid seen
        # (lootlog.DUNGEON, GATE, BREAK, RAID): a won break posts the dungeon
        # victory line, so the loot log asks which it was.
        self.loot_event: str | None = None
        self.loot = LootRecorder(self.channel_id, event_kind=lambda: self.loot_event, by_name=self.on_twitch and not self.on_kick)
        self.chat_bursts = ChatBursts(self.send_burst_line, town=self.channel_name, on_drops=self.loot.on_drops)
        # Auto join refunds (bot/autojoinrefund.py), in towns that have them on
        self.autojoin: AutoJoinTracker | None = AutoJoinTracker(
            self.channel_id, lambda: self.get_players(fresh=True), self.wait_for_dungeon_start,
            town=self.channel_name, cached_players=self.cached_players,
        ) if self.autojoin_refunds else None
        
        self.update_events_routine_first_iteration = True
        self.scroll_queue: deque[QueuedScroll] = deque()
        self.scroll_queue_failures = 0
        self.scroll_in_use: QueuedScroll | None = None  # Queue head the routine is currently trying to use
        self.scroll_queue_hold_until: float = 0.0  # time.monotonic() before which no scroll is sent
        self.events_known: bool = True  # Whether the last event queries were answered
        self.events_answered_at: float = 0.0  # time.monotonic() at which the last answered event queries were sent
        # Each kind of event notification's last dungeon or raid `count`, so an
        # event is announced once however often its state flickers.
        self.notified_counts: dict[str, int] = {}
        # time.monotonic() of the last message that ended the game's auto join
        # step, by kind (autojoinrefund.RAID, DUNGEON)
        self.autojoin_done_at: dict[str, float] = {}
        self.next_stream_quest_check: float = time.time() + STREAM_QUEST_CHECK_SECONDS
        self.scroll_uses: deque[float] = deque(maxlen=200)
        # monotonic time of the last tower boss rush message, None when none is on
        self.tower_rush_seen_at: float | None = None
        self.saved_stream_quest_offers: list[StreamQuestOffer] = []
        self.saved_stream_quest_offers_day = None
        self.watched_stream_quest: RunningQuest | None = None
        self.watched_stream_quest_answered_at: float = 0

    async def save_scroll_queue(
        self, *, redeemed: KickRedemptionEvent | None = None,
        used: Iterable[QueuedScroll] = (), refunded: Iterable[QueuedScroll] = (),
    ):
        """Saves the queue, together with what that means for scrolls paid with a Kick reward.

        If the bot stops at any point, a Kick redemption is still queued with its scroll in the
        queue, or neither. Kick is told by bot/kick/rewards.py.

        Args:
            redeemed: The redemption that paid for a scroll that was just added.
            used, refunded: Entries that were just taken off.
        """
        async with get_async_session() as session:
            if redeemed is not None:
                await redeemed.data.queue_in(session)
            for item in used:
                if item.reward_redemption_id and item.platform == KICK:
                    await kick_rewards.move(session, item.reward_redemption_id, kick_rewards.QUEUED, kick_rewards.ACCEPT)
            for item in refunded:
                if item.reward_redemption_id and item.platform == KICK:
                    await kick_rewards.refund(
                        session, item.reward_redemption_id, kick_rewards.QUEUED, "the scroll left the queue unused")
            encoded = []
            for item in self.scroll_queue:
                encoded.append({
                    "scroll": item.scroll.value,
                    "reward_id": item.reward_id,
                    "reward_redemption_id": item.reward_redemption_id,
                    "user_id": item.user_id,
                    "credits_spent": item.credits_spent,
                    **({"platform": item.platform} if item.platform != TWITCH else {}),
                })
            await db_utils.update_scroll_queue(session, self.channel_id, encoded)
    
    async def load_scroll_queue(self):
        encoded = []
        async with get_async_session() as session:
            encoded = await db_utils.get_scroll_queue(session, self.channel_id) or []
        decoded = []
        for item in encoded:
            decoded.append(QueuedScroll(
                scroll=ScrollType(item['scroll']),
                reward_id=item['reward_id'],
                reward_redemption_id=item['reward_redemption_id'],
                user_id=item['user_id'],
                credits_spent=item['credits_spent'],
                platform=item.get('platform', TWITCH),
            ))
        self.scroll_queue = deque(decoded)
        
    async def start(self):
        if self.monitoring_paused:
            return
        
        await self.load_scroll_queue()        

        self.game_query.bind()
        self.update_mult_routine.start()
        self.update_events_routine.start()
        self.backup_state_data_routine.start(instant=False)
        self.auto_restart_routine.start()
        self.dungeon_killswitch_routine.start()
        self.update_middleman_connection_status_routine.start()
        self.town_level_notification_routine.start()
        self.scroll_queue_routine.start()
        self.stream_quest_routine.start()
        if self.ravenbot_fallback is not None:
            self.ravenbot_fallback_routine.start()

    async def stop(self):
        self.update_mult_routine.cancel()
        self.update_events_routine.cancel()
        self.backup_state_data_routine.cancel()
        self.auto_restart_routine.cancel()
        self.dungeon_killswitch_routine.cancel()
        self.update_middleman_connection_status_routine.cancel()
        self.town_level_notification_routine.cancel()
        self._bursts().cancel()
        self.scroll_queue_routine.cancel()
        self.stream_quest_routine.cancel()
        self.ravenbot_fallback_routine.cancel()

    async def relog_helper(self) -> None:
        """Have a random helper leave and rejoin, which has the game and RavenNest agree on it again."""
        if self.helper_commands == BOT:
            await self._have_helpers("relog", self.manager.helper_actions.relog_random(self))
        else:
            await self.multichat("?resync")

    async def ask_multiplier(self) -> None:
        """Have a helper ask for the multiplier, whose answer updates the game's."""
        if self.helper_commands == BOT:
            await self._have_helpers(
                "ask for the multiplier", self.manager.helper_actions.ask_multiplier(self), wait=ASK_MULTIPLIER_WAIT,
            )
        else:
            await self.multichat(f"?say {self.ravenbot_prefixes[0]}multiplier")

    async def _have_helpers(self, what: str, action: Awaitable[ActionResult], *, wait: float | None = None) -> None:
        """Runs one of `HelperActions` for the town and logs what came of it. Raises nothing.

        After `wait` seconds the caller goes on, and so does the action by itself: cutting it
        off could leave a helper out of the town.
        """
        async def run() -> None:
            try:
                result = await action
            except Exception:
                logger.error(f"{self.channel_name}: helpers failed to {what}", exc_info=True)
                return
            logger.log(
                logging.INFO if result.ok else logging.WARNING,
                f"{self.channel_name}: had helpers {what}: {result.message}",
            )

        task = asyncio.create_task(run())
        _helper_tasks.add(task)
        task.add_done_callback(_helper_tasks.discard)
        _, late = await asyncio.wait({task}, timeout=wait)
        if late:
            logger.warning(f"{self.channel_name}: not waiting any longer for the helpers to {what}")

    async def multichat(self, text: str) -> None:
        """Sends a command through multichat as the town, or to chat if multichat fails."""
        if self.helper_commands == BOT:
            logger.error(f"{self.channel_name}: not sending {text} to multichat, the bot commands its helpers")
            return
        r = await send_multichat_command(
            text=text,
            user_id=self.channel_id,
            user_name=self.channel_name,
            channel_id=self.channel_id,
            channel_name=self.channel_name
        )
        if r['status'] != 200:
            await self.send_chat_message(text)

    async def send_chat_message(self, message: str, ignore_error: bool = False, reply_id: Optional[str] = None):
        """Says something in the town's chat: in each one the bot can write in, a reply only where
        the message it answers is. On Kick it never waits for the message to be posted, and doesn't raise."""
        platforms = [self.platform_of_message(reply_id)] if reply_id else self.link.platforms
        if KICK in platforms:
            self._say_on_kick(message, reply_id)
        if TWITCH not in platforms:
            return
        if not self.can_chat_on(TWITCH):
            logger.debug(f"{self.channel_name} has no chat the bot can write in: {message}")
            return
        try:
            await self.chat.send_message(self.channel_name, message, reply_id=reply_id)
            await self.monitor_ravenfall_command(content=message)
        except Exception as e:
            if not ignore_error:
                raise e
            else:
                logger.warning(f"Failed to send chat message for {self.channel_name}: {e}")
    
    async def send_announcement(self, message: str, color: str = None, ignore_error: bool = True):
        """An announcement on Twitch, and a plain message on Kick, which has none."""
        if self.on_kick:
            self._say_on_kick(message)
        if not self.can_chat_on(TWITCH):
            logger.debug(f"{self.channel_name} has no chat the bot can write in: {message}")
            return
        try:
            await self.chat.twitch.send_chat_announcement(self.channel_id, get_settings().bot_user_id, message, color)
        except Exception as e:
            if not ignore_error:
                raise e
            else:
                logger.warning(f"Failed to send announcement for {self.channel_name}: {e}")

    def platform_of_message(self, message_id: str) -> str:
        """The platform a chat message's id is from."""
        if len(self.link.platforms) == 1:
            return self.link.platforms[0]
        kick = self.kick
        return KICK if message_id in self.kick_message_ids or kick is not None and kick.has_seen(message_id) else TWITCH

    @property
    def kick_message_ids(self) -> deque[str]:
        """The last Kick messages RavenBot sent a command for. The bot may not have seen them itself yet."""
        return self.__dict__.setdefault("_kick_message_ids", deque(maxlen=200))

    def _is_command_text(self, text: str) -> bool:
        return text.lstrip().startswith((*self.ravenbot_prefixes, get_settings().helper_command_prefix))

    def _say_on_kick(self, text: str, reply_id: str | None = None) -> None:
        """Queues a message for Kick chat. What the bot can't post there goes out through the hosted
        RavenBot, if the bot kept something back lately and viewers may be waiting for it."""
        if self._is_command_text(text):
            # The hosted RavenBot would run it, as an ordinary viewer's
            logger.debug(f"{self.channel_name}: not saying {text} on Kick, it's a command")
            return
        text = " - ".join(text.splitlines())
        if self.can_chat_on(KICK):
            said_at = time.monotonic()
            self.kick.send_soon(self.channel_id, text, reply_to=reply_id).add_done_callback(
                lambda done: self._said_on_kick(done, text, reply_id, said_at)
            )
        elif time.monotonic() < self.kick_owed_until:
            self._hand_to_ravenbot(text, reply_id)
        else:
            logger.debug(f"{self.channel_name} has no Kick chat the bot can write in: {text}")

    def _said_on_kick(
        self, done: concurrent.futures.Future[SendResult], text: str, reply_id: str | None, said_at: float,
    ) -> None:
        if done.cancelled() or done.exception() is not None:
            return
        result = done.result()
        # Only what certainly isn't there: never twice
        if result.ok or result.status is SendStatus.UNKNOWN or result.message_ids:
            return
        if time.monotonic() - said_at < KICK_HANDOVER_SECONDS:
            self._hand_to_ravenbot(text, reply_id)

    def _hand_to_ravenbot(self, text: str, reply_id: str | None) -> None:
        if not self.link.hosted or not self.manager.middleman_connected:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # the bot is stopping
            return
        logger.info(f"{self.channel_name}: the bot can't post on Kick, so RavenBot says: {text}")
        self._in_background(self.send_message_as_ravenbot(text, reply_id or "", KICK))

    def _in_background(self, work: Coroutine) -> None:
        """Runs something nobody waits for, and logs it if it fails."""
        async def run() -> None:
            try:
                await work
            except Exception:
                logger.exception(f"{self.channel_name}: {work.__qualname__} failed")

        task = asyncio.create_task(run())
        _background.add(task)
        task.add_done_callback(_background.discard)

    async def say_game_answer(self, answer: dict, text: str) -> bool:
        """Says what the game answered to something the bot sent, as RavenBot does on Twitch: "@name text".

        For hosted towns, whose RavenBot isn't given those answers. Never raises, because what was
        sent has happened. Returns False if chat can't have it.
        """
        name = ((answer.get('Recipent') or {}).get('PlatformUserName') or '').lstrip('@')
        text = text.strip()
        if not text or not self.has_chat:
            return False
        try:
            await self.send_chat_message(f"@{name} {text}" if name else text, ignore_error=True)
        except Exception:
            logger.warning(f"{self.channel_name}: could not say the game's answer: {text}", exc_info=True)
            return False
        return True

    async def command_game(self, message: str) -> None:
        """Sends the game a command whose answer, if there is one, belongs in chat. Doesn't wait for it."""
        if self.link.hosted:
            self._in_background(self._command_and_say(message))
        else:
            await self.link.send_to_game(message)  # RavenBot gets the answer

    async def _command_and_say(self, message: str, unanswered: str = "") -> None:
        """`command_game` on a hosted town. Says `unanswered` if the game took it and said nothing."""
        response = await self.link.send_to_game_and_wait(message, timeout=COMMAND_ANSWER_WAIT)
        if not response.get('success'):
            logger.warning(f"{self.channel_name}: could not send a command to the game: {response.get('error')}")
            return
        answers = [] if response.get('timeout') else response.get('responses') or []
        for answer in answers:
            # As if it came the usual way, which translates it, or blocks it
            out = await self.process_ravenfall_message(
                {**answer}, MessageMetadata(source="client", connection_id=self.link.connection_id, is_api=True),
            )
            if out is None or out.get('block') is True:
                continue
            text = out.get('Format') or ''
            if out.get('Args'):
                text = self.rfloc.translate_string(text, out['Args'], self.rfloc.identify_string(text))
            await self.say_game_answer(out, text)
        if not answers and unanswered:
            await self.send_chat_message(unanswered, ignore_error=True)

    async def run_streamer_command(self, command: str, identifier: str, content: Any = None, ignore_error: bool = False):
        """Run a game command only the streamer or a moderator may: `command` ("tower rush stop")
        said in Twitch chat where everyone sees it, or, while the bot isn't there, sent to the game
        as the streamer with the `identifier` and `content` RavenBot would send. On Kick the official
        RavenBot takes what the bot says for a viewer's, so there chat only hears the game's answer,
        or what was done."""
        if self.can_chat_on(TWITCH):
            await self.send_chat_message(f"{self.ravenbot_prefixes[0]}{command}", **({"ignore_error": True} if ignore_error else {}))
            return
        message = RavenBotTemplates.command(await self.streamer_sender(), identifier, content)
        if self.link.hosted:
            logger.info(f"{self.channel_name}: sending !{command} to the game as the streamer")
            self._in_background(self._command_and_say(message, f"Sent {self.ravenbot_prefixes[0]}{command} to the game."))
            return
        response = await self.link.send_to_game(message)
        if response.get('success'):
            logger.info(f"{self.channel_name}: sent !{command} to the game as the streamer")
            if self.can_chat_on(KICK):
                await self.send_chat_message(f"Sent {self.ravenbot_prefixes[0]}{command} to the game.", ignore_error=True)
        else:
            logger.warning(f"{self.channel_name}: could not send !{command} to the game: {response.get('error')}")

    async def set_town_boost(self, skill: str):
        skill = skill.lower()
        await self.run_streamer_command(f"town {skill}", "set_village_huts", skill)

    async def streamer_sender(self) -> dict:
        """Sender data for the town's streamer."""
        if not self.on_twitch:
            # Not whoever has the town's name on Kick: with IsBroadcaster they would run the town
            kick = KickId.try_parse(getattr(self, "kick_user_id", ""))
            return SenderBuilder(
                username=self.channel_name.lower(),
                display_name=self.channel_name,
                platform=KICK if kick else None,
                platform_id=str(kick) if kick else None,
                is_broadcaster=True,
            ).build()
        sender = dict(await self.get_sender_data(self.channel_name) or {})
        if not sender.get('PlatformId'):
            sender = SenderBuilder(
                username=self.channel_name.lower(),
                display_name=self.channel_name,
                platform_id=str(self.channel_id),
            ).build()
        sender['IsBroadcaster'] = True
        return sender

    async def send_message_as_ravenbot(self, text: str, cid: str, platform: str | None = None):
        """Has RavenBot say something, as a reply if `cid` is a chat message's id."""
        message = {
            "Identifier": "message",
            "CorrelationId": cid,
            "Recipent": {
                "UserId": "00000000-0000-0000-0000-000000000000",
                "CharacterId": "00000000-0000-0000-0000-000000000000",
                "Platform": platform or self.link.platforms[0],
                "PlatformId": "",
                "PlatformUserName": ""
            },
            "Format": text,
            "Args": []
        }
        await self.link.send_to_ravenbot(json.dumps(message))

    async def send_fallback_chat(self, text: str, reply_id: Optional[str]):
        """Posts a message RavenBot dropped. Not through send_chat_message: it is no command to watch."""
        await self.chat.send_message(self.channel_name, text, reply_id=reply_id)

    def expect_ravenbot_chat(self, message: RavenfallMessage):
        """A game message the middleman is passing on to RavenBot, to resend if RavenBot drops it."""
        if self.ravenbot_fallback is not None and self.can_chat_on(TWITCH):
            self.ravenbot_fallback.expect(message)

    @routine(delta=timedelta(seconds=0.25), max_attempts=99999)
    async def ravenbot_fallback_routine(self):
        if self.ravenbot_fallback is not None and self.can_chat_on(TWITCH):
            await self.ravenbot_fallback.flush()

    async def event_twitch_message(self, message: ChatMessage):
        seen = TownMessage.from_twitch(message, self.channel_id)
        if self.ravenbot_fallback is not None and seen.is_ravenbot:
            self.ravenbot_fallback.seen(message.text)
        await self.twitch_message_waiter.process_message(seen)
        await self.event_chat_message(seen)

    async def event_kick_message(self, message: IncomingMessage):
        # Every message the bot or RavenBot posts comes back. Neither is a command
        if not (message.is_own or message.is_ravenbot):
            await self.event_chat_message(TownMessage.from_kick(message))

    async def event_chat_message(self, message: TownMessage):
        """What the town itself does with a chat message, beside the bot's own commands."""
        if not self.monitoring_paused:
            await self.monitor_ravenfall_command(message=message)
        # Without the invisible characters chat clients add to repeat a message
        stripped_text = filter_text(message.text)
        if not stripped_text:
            return
        command = None
        arguments = []
        if stripped_text[0] in self.ravenbot_prefixes:
            parts = stripped_text[1:].split()
            if parts:
                command = parts[0].lower()
                arguments = parts[1:]
        if message.is_first and command == "join":
            await self.first_time_joiner(message)
        if command in SCALE_COMMANDS:
            self.record_scale_command(message.id, arguments[0] if arguments else None)
        if command == "show" and arguments and self.manager.middleman_connected:
            await self.show_for_anyone(message, arguments[0])
        # Without the middleman, RavenBot gets the command and answers it by itself
        # On Kick it's answered when RavenBot's command comes, which says who the chatter is in the game
        if command == "inspect" and self.manager.middleman_connected and message.platform == TWITCH:
            asyncio.create_task(self.answer_inspect(message, arguments))

    async def answer_inspect(self, message: TownMessage, arguments: list[str]):
        """Answer a Twitch chatter's !inspect, of themselves or of the player they name."""
        target = arguments[0].lstrip('@') if arguments else message.login
        await self._inspect(
            RavenBotTemplates.inspect(username=target, correlation_id=message.id), message.id,
            lambda **freshness: self.get_player(target, **freshness), own=target.lower() == message.login.lower(),
        )

    async def answer_kick_inspect(self, message: RavenBotMessage):
        """Answer a Kick chatter's !inspect, which RavenBot has sent and the game doesn't get by itself.

        RavenBot's sender is the player to inspect. If it's the chatter, their Kick name can be another
        player's, so they are found by whose the characters are.
        """
        sender, reply_id = message['Sender'], message['CorrelationId']
        kick = KickId.try_parse(sender.get('PlatformId'))
        name = (sender.get('Username') or '').lstrip('@')

        async def find(**freshness) -> Player | None:
            if kick is None:
                return await self.get_player(name, **freshness)
            players = await self.get_players(**freshness)
            if players is None:
                return None
            known = self.identities.known(kick) if self.identities is not None else None
            user_id = str(known.user_id if known is not None else kick.own_user_id)
            if player := (await players_of(players, [user_id])).get(user_id):
                return player
            player = next((p for p in players if str(p.get('name', '')).casefold() == name.casefold()), None)
            # Theirs, or somebody else's
            return {} if player is None or await character_owners([player['id']]) else player

        if kick is not None:
            try:
                player = await find(timeout=INSPECT_FIRST_WAIT, suppress_timeout_error=True)
            except Exception:
                logger.warning(f"{self.channel_name}: could not look up {name} for !inspect", exc_info=True)
                player = None
            if player:
                sender = {**sender, 'CharacterId': player['id']}
            elif player == {} and (sender.get('Id') or NO_ACCOUNT) == NO_ACCOUNT:
                # Without an account to go by the game would take whoever has the name
                await self._reply_not_playing(reply_id, own=True)
                return
        await self._inspect(
            json.dumps({**message, 'Sender': sender}), reply_id, find, own=kick is not None, platform=KICK,
        )

    async def _inspect(
        self, request_message: str, reply_id: str, find: Callable[..., Awaitable[Player | None]], *, own: bool,
        platform: str = TWITCH,
    ):
        """Send an !inspect to the game and post its answer, or say the player isn't playing.

        The game answers nothing for a player who isn't in town, and nothing
        while it hangs preparing a gate or a break. It answers queries only once
        it's free again, so if the game is slow, a fresh `players` query tells
        the two apart. The middleman drops an answer that comes after its wait,
        so the request waits as long as a hang can last.
        """
        request = asyncio.create_task(self.link.send_to_game_and_wait(request_message, timeout=INSPECT_MAX_WAIT))
        player = None
        done, _ = await asyncio.wait({request}, timeout=INSPECT_FIRST_WAIT)
        if not done:
            try:
                player = await find(fresh=True, timeout=INSPECT_MAX_WAIT, suppress_timeout_error=True)
            except Exception:
                logger.warning(f"{self.channel_name}: could not look up a player for !inspect", exc_info=True)
            if player == {}:
                done, _ = await asyncio.wait({request}, timeout=INSPECT_GRACE)
                if not done:
                    request.cancel()
                    await self._reply_not_playing(reply_id, own)
                    return
        try:
            response = await request
        except Exception:
            logger.exception(f"Failed to inspect in {self.channel_name}")
            return
        if response.get('responses'):
            await self._pass_on_reply(response['responses'][0], reply_id, platform)
        elif not response.get('timeout', False):
            logger.error(f"Failed to inspect in {self.channel_name}: {response.get('error')}")
        elif player and player.get('id'):
            # In town, but the game never answered: the link needs only the character id
            await self.send_chat_message(
                f"https://www.ravenfall.stream/inspect/{player['id']}", reply_id=reply_id, ignore_error=True
            )
        else:
            await self._reply_not_playing(reply_id, own)

    async def _pass_on_reply(self, reply: dict, reply_id: str | None, platform: str) -> None:
        """Have RavenBot post what the game answered the bot."""
        if platform == KICK:
            # The hosted RavenBot only posts on Kick what is for a Kick user. The sender the game
            # answered may have had no platform
            reply = {**reply, 'Recipent': {**(reply.get('Recipent') or {}), 'Platform': KICK}, 'CorrelationId': reply_id}
        await self.link.send_to_ravenbot(json.dumps(reply))

    async def _ask_for_ravenbot(self, message: str, reply_id: str | None) -> None:
        """Send the game a command and have RavenBot post the answer. On a hosted town that's the
        only way the answer to something the bot sent gets there."""
        platform = self.platform_of_message(reply_id) if reply_id else self.link.platforms[0]
        response = await self.link.send_to_game_and_wait(message)
        for reply in response.get('responses') or ():
            await self._pass_on_reply(reply, reply_id, platform)

    async def _reply_not_playing(self, reply_id: str, own: bool):
        if own:
            text = "You are not currently playing. Use !join to start playing!"
        else:
            text = "The user you are trying to inspect is not currently playing."
        await self.send_chat_message(text, reply_id=reply_id, ignore_error=True)

    async def event_ravenbot_message(self, message: RavenBotMessage):
        await self.ravenbot_waiter.process_message(message)

    async def event_ravenfall_message(self, message: RavenfallMessage):
        for listener in list(self.ravenfall_message_listeners):
            try:
                listener(message)
            except Exception:
                logger.warning("A game message listener failed", exc_info=True)
        await self.ravenfall_waiter.process_message(message)

    # Messages from ravenbot
    async def process_ravenbot_message(self, message: RavenBotMessage, metadata: MessageMetadata):
        if not self.from_twitch(message):
            return await self.process_other_platform_command(message)
        platform_id = message['Sender']['PlatformId']
        if not platform_id:
            if message['Identifier'] in ('observe', 'set_player_scale'):
                self.named_observes.append(message['CorrelationId'])
            if message['Identifier'] in ('observe', 'travel', 'set_player_scale'):
                message['Sender'] = await self.get_sender_data(message['Sender']['Username'].lower())
                if message['Sender']['PlatformId'] is not None:
                    logger.info(f"Replaced sender data for {message['Sender']['Username']}")
            return message

        # sometimes "server-request" is the platform ID
        if not platform_id.isdigit():
            return message

        asyncio.create_task(self.record_user(
            int(platform_id),
            message['Sender']['Username'],
            message['Sender']['Color'],
            message['Sender']['DisplayName']
        ))
        asyncio.create_task(self.record_sender_data(message['Sender']))

        if message['Identifier'] == 'island_info':
            self.island_info_requests.append(message['CorrelationId'])
        elif message['Identifier'] == 'task':
            asyncio.create_task(self.fetch_training(message['Sender']['Username'], wait_first=True))
        elif message['Identifier'] == 'leave':
            await self.fetch_training(message['Sender']['Username'])
        elif not self.answers_for_ravenbot(TWITCH):
            # The bot can't answer in chat, so the game does
            return message
        elif message['Identifier'] == 'inspect':
            return None
        elif message['Identifier'] == 'get_loot':
            # The bot answers !loot from its loot log (bot/cogs/loot.py); the game never sees it
            return None
        elif message['Identifier'] == 'tower_command' and self.tower_vote_command(message):
            # The bot runs !tower close and !tower rush stop as chat votes (bot/cogs/tower_vote.py)
            return None
        elif message['Identifier'] == 'tower_command' and self.refuses_tower_rush(message):
            return None
        elif message['Identifier'] == 'set_player_scale':
            await self._scale_named_player(message)

        return message

    async def _scale_named_player(self, message: RavenBotMessage) -> None:
        """RavenBot only scales a named player for moderators and scales everyone else
        themselves; scale the named player for anyone."""
        sender = message['Sender']
        if sender.get('IsModerator') or sender.get('IsBroadcaster'):
            return
        target = await self.scale_target(message['CorrelationId'])
        if target and target.lower() != sender['Username'].lower():
            # The game answers an absent target with "You are not currently
            # playing", which reads as if it were about the sender.
            self.named_observes.append(message['CorrelationId'])
            message['Sender'] = await self.get_sender_data(target)
            logger.info(f"{self.channel_name}: {sender['Username']} scaled {target}")

    def from_twitch(self, message: RavenBotMessage) -> bool:
        """Whether a RavenBot message is a Twitch chatter's. RavenBot names no platform for some senders."""
        if not self.on_twitch:
            return False
        platform = ((message.get('Sender') or {}).get('Platform') or '').lower()
        return platform not in self.link.platforms or platform == TWITCH

    async def process_other_platform_command(self, message: RavenBotMessage) -> RavenBotMessage | None:
        """A command from a Kick chat. The game gets every one, except what the bot answers itself
        while it can chat there, as on Twitch. Its users' ids aren't Twitch ids: they are kept
        apart, and only `Identities` makes user ids of them."""
        sender = message.get('Sender') or {}
        username = (sender.get('Username') or '').lower()
        if not username:
            return message
        identifier = message['Identifier']
        if message.get('CorrelationId'):
            self.kick_message_ids.append(message['CorrelationId'])
        if identifier == 'inspect' and self.answers_for_ravenbot(KICK):
            # Without a platform id it names another player
            if KickId.try_parse(sender.get('PlatformId')) is not None:
                self._remember_platform_sender(username, sender)
            self._in_background(self.answer_kick_inspect(message))
            return None
        if sender.get('PlatformId'):
            if KickId.try_parse(sender['PlatformId']) is not None:
                self._remember_platform_sender(username, sender)
            if identifier == 'task':
                asyncio.create_task(self.fetch_training(username, wait_first=True))
            elif identifier == 'leave':
                await self.fetch_training(username)
            elif identifier == 'island_info':
                self.island_info_requests.append(message['CorrelationId'])
            elif identifier in ('get_loot', 'tower_command', 'set_player_scale') and self.answers_for_ravenbot(KICK):
                if identifier == 'set_player_scale':
                    await self._scale_named_player(message)
                elif identifier == 'get_loot' or self.tower_vote_command(message):
                    self._in_background(self._answer_if_chat_is_missing(message))
                    return None
                elif self.refuses_tower_rush(message):
                    return None
            return message
        if identifier in ('observe', 'set_player_scale'):
            self.named_observes.append(message['CorrelationId'])
        if identifier in ('observe', 'travel', 'set_player_scale') and username in self.platform_senders:
            message['Sender'] = dict(self.platform_senders[username])
        return message

    async def _answer_if_chat_is_missing(self, message: RavenBotMessage) -> None:
        """Let the game answer a Kick command after all when the bot never got the chat message with
        it, which it would have answered."""
        await asyncio.sleep(CHAT_COMMAND_WAIT)
        kick = self.kick
        if kick is not None and kick.has_seen(message['CorrelationId']):
            return
        logger.warning(f"{self.channel_name}: a {message['Identifier']} never showed up in Kick chat, so the game gets it")
        await self._ask_for_ravenbot(json.dumps(message), message['CorrelationId'])

    def _remember_platform_sender(self, username: str, sender: dict) -> None:
        seen = self.platform_senders.get(username)
        if seen is not None and seen.get('PlatformId') != sender['PlatformId']:
            # The name is one's Kick name and another's Ravenfall account's: it's nobody's id then
            sender = {**sender, 'Id': NO_ACCOUNT, 'CharacterId': NO_ACCOUNT, 'Platform': None, 'PlatformId': None}
            self.platform_senders[username] = sender
            return
        self.platform_senders[username] = sender
        if self.identities is not None and (sender.get('Platform') or '').lower() == KICK:
            self.identities.note_sender(sender)
            asyncio.create_task(self.record_kick_sender_data(sender))

    def tower_vote_command(self, message: RavenBotMessage) -> bool:
        """Whether a `tower_command` is `!tower close` or `!tower rush stop` (in any of the
        game's words), which the bot takes over with a chat vote and keeps from the game.

        The bot's own account is let through: the freeze watch ends a rush with
        `!tower rush stop` in chat (`stop_tower_rush`).
        """
        try:
            arguments = json.loads(message.get('Content') or '""')
        except (TypeError, ValueError):
            return False
        if not isinstance(arguments, str):
            return False
        if not (eventinfo.tower_closes(arguments) or eventinfo.tower_rush_stops(arguments)):
            return False
        sender = message['Sender']
        # RavenBot names no platform for some Twitch senders
        return not is_bot(sender.get('Platform') or TWITCH, sender.get('PlatformId'))

    async def force_tower_command(self, arguments: str, *, correlation_id: str | None = None) -> None:
        """Send `!tower <arguments>` straight to the game as the streamer, so the game
        carries it out at once (it only counts a viewer's as a vote). Doesn't depend on
        the bot's account being a moderator, and the game's reply, if any, goes to chat
        as a reply to `correlation_id`."""
        await self._send_tower_command(await self.streamer_sender(), arguments, correlation_id)
        logger.info(f"{self.channel_name}: sent !tower {arguments} as the streamer")

    async def send_tower_as(
        self, username: str, arguments: str = "", *, correlation_id: str | None = None, sender: dict | None = None,
    ) -> None:
        """Send `!tower <arguments>` to the game as `username`, with their recorded sender
        data (the game copies the sender onto the player, so a bare one blanks their badges),
        or with `sender` where the name isn't enough."""
        sender = sender or await self.get_sender_data(username.lower())
        await self._send_tower_command(sender, arguments, correlation_id)

    async def _send_tower_command(self, sender: dict, arguments: str, correlation_id: str | None) -> None:
        message = RavenBotTemplates.tower_command(sender, arguments, correlation_id=correlation_id)
        if self.link.hosted and correlation_id:
            self._in_background(self._ask_for_ravenbot(message, correlation_id))
        else:
            await self.command_game(message)

    def refuses_tower_rush(self, message: RavenBotMessage) -> bool:
        """Whether to keep a `!tower rush` from the game: any that starts a rush while a
        restart over long freezes is pending (a restart waits for tower bosses, and a
        rush's don't stop; bot/freezewatch.py). Chat hears why, as the game says nothing.
        """
        if not self.freeze_restart_pending():
            return False
        try:
            arguments = json.loads(message.get('Content') or '""')
        except (TypeError, ValueError):
            return False
        if not isinstance(arguments, str) or not eventinfo.tower_rush_starts(arguments):
            return False
        username = message['Sender'].get('Username', '')
        logger.info(
            f"{self.channel_name}: refused {username}'s !tower {arguments} (a restart over long freezes is pending)"
        )
        reply = "Boss rushes are off until Ravenfall restarts: its loading freezes have gotten long."
        asyncio.create_task(self.send_chat_message(reply, reply_id=message['CorrelationId'], ignore_error=True))
        return True

    async def show_for_anyone(self, message: TownMessage, target: str):
        """Point the camera at a named player or island for any chatter.

        RavenBot refuses a named !show unless the chatter is a moderator (or a
        VIP naming an island) and sends the game nothing, so the bot sends it.
        RavenBot still posts its "no permission" reply.
        """
        target = target.lstrip('@').lower()
        if not target:
            return
        is_mod = message.is_moderator or message.is_broadcaster
        if is_mod or (message.is_vip and target in RAVENBOT_SHOW_ISLANDS):
            return
        self.named_observes.append(message.id)
        await self.command_game(
            RavenBotTemplates.observe(
                username=target,
                correlation_id=message.id,
                sender=await self.get_sender_data(target),
            ),
        )
        logger.info(f"{self.channel_name}: {message.login} pointed the camera at {target}")

    def record_scale_command(self, message_id: str, target: str | None):
        """Remember a !big/!small chat message and the player it names, if any."""
        now = time.time()
        for key, (seen, _) in list(self.scale_commands.items()):
            if now - seen > SCALE_COMMAND_TTL:
                self.scale_commands.pop(key, None)
        if target:
            target = target.lstrip('@').lower()
        self.scale_commands[message_id] = (now, target or None)

    async def scale_target(self, correlation_id: str) -> str | None:
        """The player a !big/!small chat message named, or None.

        Chat and RavenBot's message reach the bot separately, so this waits a
        moment for the chat message if RavenBot's arrived first. Chat runs on
        another event loop, so this polls rather than waiting on an Event.
        """
        deadline = time.monotonic() + SCALE_CHAT_WAIT
        while True:
            entry = self.scale_commands.pop(correlation_id, None)
            if entry is not None:
                return entry[1]
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.05)


    # Messages from ravenfall
    async def process_ravenfall_message(self, message: RavenfallMessage, metadata: MessageMetadata):
        # Make sure session data messages and other things are not processed
        if message['Identifier'] != 'message':
            return message
        message['Args'] = [
            round_skill_bonuses(arg) if isinstance(arg, str) else decode_obscured(arg)
            for arg in message['Args'] or []
        ]
        match = self.rfloc.identify_string(message['Format'])
        key = ""
        if match is not None:
            key = match.key
        if key in QUEST_END_KEYS:
            self.watched_stream_quest = None
            self.next_stream_quest_check = time.time() + STREAM_QUEST_END_DELAY_SECONDS
        elif key in SCROLL_USE_KEYS:
            counted = self.scroll_uses[-1] if self.scroll_uses else 0
            if self.helper_commands != BOT or time.time() - counted >= SCROLL_COUNTED_SECONDS:
                self.scroll_uses.append(time.time())
        elif key in eventinfo.TOWER_RUSH_KEYS:
            self.tower_rush_seen_at = time.monotonic()
            if key == "tower_rush_started" and self.freeze_restart_pending():
                # A rush vote passed on its own while the restart waits
                self.rush_stops.new_rush()
                asyncio.create_task(self.stop_tower_rush())
        elif key in eventinfo.TOWER_RUSH_END_KEYS:
            self.tower_rush_seen_at = None
        elif key in freezewatch.RUSH_STOP_VOTE_KEYS:
            self.note_rush_stop_vote(message)
        if self.helper_commands == MULTICHAT and (helpers := getattr(self.manager, "helpers", None)) is not None:
            # In the other towns `HelperActions` has taken it off
            multichat_scroll_use(helpers, self.channel_id, match, message)
        if key == "not_playing" and message['CorrelationId'] in self.named_observes:
            return {'block': True}
        platform = (message['Recipent']['Platform'] or '').lower()
        if (
            key == "busy_in_tower" and message['CorrelationId'] in self.island_info_requests
            and self.answers_for_ravenbot(platform)
        ):
            # !where refuses in the tower; say where in the tower instead
            asyncio.create_task(self.reply_tower_location(
                message['Recipent']['PlatformUserName'], message['CorrelationId'], self._kick_character(message),
            ))
            return {'block': True}
        if match is not None and key in EVENT_INFO_KEYS:
            try:
                self.event_info.update(key, match.extract_args(message['Format'], message['Args']))
            except Exception:
                logger.exception(f"{self.channel_name}: could not read event message {message['Format']!r}")
            self.note_loot_event_message(key)
        if match is not None and (key in ANNOUNCEMENT_SOURCES or key in ONE_PLAYER_KEYS):
            self._record_loot(message, match, key)
        if match is not None and key in autojoinrefund.TRACKED_KEYS:
            self._track_autojoin(message, match, key)
        if match is not None and key in AUTOJOIN_DONE_KEYS:
            self.autojoin_done_at[AUTOJOIN_DONE_KEYS[key]] = time.monotonic()
        message_args = message['Args']
        additional_args = {}
        translation_key = None
        is_ravebridge_start = key == "ravebridge_start" or (
            (message.get('Category') or '').lower() == 'ravebridge'
            and any(tag.lower() == 'start' for tag in message.get('Tags') or [])
        )
        if is_ravebridge_start and self.auto_end_ravebridge:
            ravebridge_cd = self.cooldowns.scoped(
                "ravebridge_start",
                CooldownBucket(rate=1, per=60)
            )
            if not ravebridge_cd.is_rate_limited():
                ravebridge_cd.update_rate_limit()
                await self.run_streamer_command("ravebridge end", "quest_command", "ravebridge end")
        # Without chat the bot can't announce these itself
        if platform == 'system' and key in (
                "dungeon_spawned", "dungeon_auto_joined", "dungeon_auto_joined_count", "dungeon_countdown",
                "raid_start", "raid_auto_joined", "raid_auto_joined_count", 
                "multiplier_ends", "multiplier_ended") and self.answers_for_ravenbot(platform):
            return {'block': True}
        if platform == 'twitch':
            asyncio.create_task(self.record_character(
                message['Recipent']['CharacterId'],
                message['Recipent']['PlatformUserName'],
                message['Recipent']['PlatformId'],
            ))
            asyncio.create_task(self.process_auto_raid_sessionless(message.copy(), key))
            if key == "join_welcome":
            #     # Auto raid is already handled in process_auto_raid_sessionless
            #     asyncio.create_task(self.restore_sailor(message['Recipent']['PlatformUserName']))
                asyncio.create_task(self.fetch_training(message['Recipent']['PlatformUserName'], wait_first=True, game_reply=True))
            elif key == "clan_join_fail":
                asyncio.create_task(self.suggest_clan(message['CorrelationId']))
        elif platform == KICK:
            # Whose character it is, RavenNest says. The recipient's id isn't proof (`note_characters`)
            char_id = self._kick_character(message)
            if char_id and self.identities is not None:
                self.identities.note_characters([char_id])
            if key == "clan_join_fail" and self.can_chat_on(KICK):
                asyncio.create_task(self.suggest_clan(message['CorrelationId']))
        if platform in PLATFORMS:
            if key in ("village_boost", "village_boost_no_boost"):
                town_level, exp_left = message_args[0], message_args[1]
                level_exp = experience_for_level(town_level+1)
                additional_args['requiredExp'] = level_exp
                additional_args['currentExp'] = (level_exp - exp_left)
                additional_args['levelPercent'] = f"{(level_exp - exp_left) / level_exp:.2%}"
            elif key == "loot" and self.answers_for_ravenbot(platform):
                loots = [x.strip() for x in message['Format'].split(". ")]
                if len(loots) > 3:
                    paste_out = []
                    paste_out.append(f"Loot gained by {message['Recipent']['PlatformUserName']} ({datetime.now(timezone.utc).strftime('%d %B %Y %H:%M:%S UTC')})")
                    paste_out.append("")
                    paste_out.extend(loots)
                    paste_url = await utils.upload_to_bin('\n'.join(paste_out))
                    await self.send_chat_message(f"{', '.join(loots[:3])} ✦ More: {paste_url}", reply_id=message['CorrelationId'])
                else:
                    await self.send_chat_message(f"{', '.join(loots)}", reply_id=message['CorrelationId'])
                return {'block': True}
            elif key == "item_use" and len(message_args) >= 2 and isinstance(message_args[1], str):
                message_args[1] = await self._shorten_item_uses(message_args[0], message_args[1])
            elif key in QUEST_EXP_KEYS:
                reward = find_reward_exp(message_args)
                if reward is None:
                    # a reward with no exp (coins, or books at the top level) can have its own translation
                    if no_exp_key(key) in self.rfloc.translated_strings or self._translation_uses(key, EXP_PERCENT_ARG):
                        translation_key = self._no_exp_translation_key(key)
                elif self._translation_uses(key, EXP_PERCENT_ARG):
                    player = await self._recipient_player(
                        message['Recipent']['PlatformUserName'], self._kick_character(message))
                    additional_args[EXP_PERCENT_ARG] = exp_percent(reward, player) or "?%"
        if match is not None and self.has_chat:
            group = self._bursts().group_for(key, announcement=platform == 'system')
            if group is not None and self.answers_for_ravenbot(platform):
                entry = self._burst_entry(message, match, key, additional_args)
                if entry is not None:
                    # an empty translation silences the message, alone or in a burst
                    if entry.text or group in (ARRIVALS, DROPS):
                        self._bursts().add(group, entry)
                    return {'block': True}
        if self.ravenfall_loc_strings_path:
            trans_str = self.rfloc.translate_string(
                message['Format'], message['Args'], match, additional_args, key=translation_key
            ).strip()
            if len(trans_str) == 0:
                return {'block': True}
            max_length = 499 if platform == KICK else 500  # what RavenBot splits at
            recipient_name = message['Recipent']['PlatformUserName'] or ""
            max_length -= len(recipient_name) + 2
            trans_strs = split_by_utf16_bytes(trans_str, max_length)
            if len(trans_strs) > 1:
                asyncio.create_task(self.send_split_msgs(message, trans_strs))
                return {'block': True}
            message['Format'] = trans_strs[0]
            message['Args'] = []
        return message
    
    @staticmethod
    def _kick_character(message: RavenfallMessage) -> str | None:
        """The character a game message to a Kick player is for. Their name in it can be the Kick one."""
        recipient = message['Recipent']
        char_id = recipient.get('CharacterId')
        is_kick = (recipient.get('Platform') or '').lower() == KICK
        return char_id if is_kick and char_id and char_id != NO_ACCOUNT else None

    async def _recipient_player(self, username: str, char_id: str | None) -> Player | None:
        """The player a game message is for: `char_id`'s (`_kick_character`), or else the one with the name."""
        if char_id is None:
            return await self.get_player(username)
        players = await self.get_players()
        if players is None:
            return None
        return next((p for p in players if str(p.get('id', '')).lower() == char_id.lower()), {})

    async def reply_tower_location(self, username: str, correlation_id: str, char_id: str | None = None):
        """Answer a !where the game refused with busy_in_tower: the tower floor, or the tower town."""
        place = "in the tower"
        try:
            player = await self._recipient_player(username, char_id)
            if player:
                place = GameCharacter(player).place_text() or place
        except Exception:
            logger.warning(f"{self.channel_name}: could not look up {username} for !where", exc_info=True)
        await self.send_chat_message(
            f"You are {place}. Use {self.ravenbot_prefixes[0]}tower leave to come back.",
            reply_id=correlation_id,
            ignore_error=True,
        )

    async def suggest_clan(self, correlation_id: str):
        """Point a chatter whose !clan join failed at this town's clan.

        Waits so the reply follows the game's failure message, which RavenBot
        (or the fallback, after 1.5 s) posts first.
        """
        clan_name = getattr(self, "clan_name", "hexahedrons")
        if not clan_name:
            return
        await asyncio.sleep(CLAN_SUGGEST_DELAY)
        await self.send_chat_message(
            f"Join my clan with {self.ravenbot_prefixes[0]}clan join {clan_name}",
            reply_id=correlation_id,
            ignore_error=True,
        )

    def _bursts(self) -> ChatBursts:
        bursts = getattr(self, "chat_bursts", None)
        if bursts is None:
            loot = getattr(self, "loot", None)
            bursts = self.chat_bursts = ChatBursts(
                self.send_burst_line, town=getattr(self, "channel_name", ""),
                on_drops=loot.on_drops if loot is not None else None,
            )
        return bursts

    def note_loot_event_message(self, key: str):
        """Note the kind of event an announcement (`eventinfo.EVENT_INFO_KEYS`) is about, for the loot log."""
        if key == "dungeon_spawned":
            self.loot_event = lootlog.GATE if self.event_info.gate is not None else lootlog.DUNGEON
        elif key.startswith("gate_"):
            self.loot_event = lootlog.GATE
        elif key == "raid_start":
            self.loot_event = lootlog.BREAK if self.event_info.brk is not None else lootlog.RAID
        elif key in ("break_grows", "break_spreads"):
            self.loot_event = lootlog.BREAK

    def _record_loot(self, message: RavenfallMessage, match, key: str):
        """Hand a loot announcement or a one-player loot message to the loot log. Never blocks."""
        loot: LootRecorder | None = getattr(self, "loot", None)
        if loot is None:
            return
        if key in ANNOUNCEMENT_SOURCES:
            loot.announcement(key)
            return
        try:
            args = match.extract_args(message['Format'], list(message['Args'] or []))
        except Exception:
            logger.warning(f"{self.channel_name}: could not read the loot in {message['Format']!r}", exc_info=True)
            return
        recipient = message['Recipent']
        platform = (recipient.get('Platform') or '').lower()
        is_twitch = platform == 'twitch'
        name = (recipient.get('PlatformUserName') or '') if platform in PLATFORMS else ''
        if char_id := self._kick_character(message):
            # The log has players by their name in the game
            players = self.cached_players() or ()
            name = next((p['name'] for p in players if str(p.get('id', '')).lower() == char_id.lower()), name)
        loot.on_message(
            key, args,
            recipient=name,
            user_id=str(recipient.get('PlatformId') or '') or None if is_twitch else None,
        )

    def _track_autojoin(self, message: RavenfallMessage, match, key: str):
        """Hand an event start, a hand join or an auto join message to the auto join tracker. Never blocks."""
        tracker: AutoJoinTracker | None = getattr(self, "autojoin", None)
        if tracker is None:
            return
        args = {}
        if key in autojoinrefund.ARGS_KEYS:
            try:
                args = match.extract_args(message['Format'], list(message['Args'] or []))
            except Exception:
                logger.warning(f"{self.channel_name}: could not read {message['Format']!r}", exc_info=True)
                return
        recipient = message['Recipent']
        char_id = recipient.get('CharacterId') if (recipient.get('Platform') or '').lower() != 'system' else None
        tracker.on_message(key, args, char_id=str(char_id) if char_id else None)

    async def wait_for_dungeon_start(self, kind: str = autojoinrefund.DUNGEON, timeout: float = 15 * 60) -> bool:
        """Wait until the town's dungeon has started (its players are `indungeon` from then). False if it didn't."""
        started = (RFChannelSubEvent.DUNGEON_STARTED, RFChannelSubEvent.DUNGEON_BOSS)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.sub_event in started:
                return True
            await asyncio.sleep(1)
        return False

    async def send_burst_line(self, text: str):
        await self.send_chat_message(text, ignore_error=True)

    def _burst_entry(self, message: RavenfallMessage, match, key: str, additional_args: dict) -> BurstEntry | None:
        """A game message for `ChatBursts`, with the text it would go out with alone, names unpinged."""
        fmt = message['Format']
        args = list(message['Args'] or [])
        try:
            named = match.extract_args(fmt, args)
        except Exception:
            logger.warning(f"{self.channel_name}: could not read the arguments of {fmt!r}", exc_info=True)
            return None
        arg_names = list(dict.fromkeys(FSTRINGS.findall(fmt)))
        shown = [
            utils.unping(a) if i < len(arg_names) and arg_names[i] in NAME_ARGS and isinstance(a, str) else a
            for i, a in enumerate(args)
        ]
        text = self.rfloc.translate_string(fmt, shown, match, additional_args).strip()
        recipient = ""
        if (message['Recipent']['Platform'] or '').lower() in PLATFORMS:
            recipient = message['Recipent']['PlatformUserName'] or ""
            if text and recipient:
                text = f"{utils.unping(recipient)}, {text}"
        return BurstEntry(key=key, args=named, text=text, recipient=recipient, raw=fmt)

    async def _shorten_item_uses(self, item_name, uses: str, shown: int = 5) -> str:
        """Cut the `!uses` recipe list to a few names and a paste link to the rest."""
        recipes = [x.strip() for x in uses.split(", ") if x.strip()]
        if len(recipes) <= shown:
            return uses
        paste_out = [f"{item_name} is used for ({len(recipes)} recipes):", ""]
        paste_out.extend(recipes)
        try:
            paste_url = await utils.upload_to_bin('\n'.join(paste_out))
        except Exception:
            logger.exception("Couldn't upload the item uses list")
            paste_url = None
        more = len(recipes) - shown
        if paste_url:
            return f"{', '.join(recipes[:shown])} and {more} more ✦ {paste_url}"
        return f"{', '.join(recipes[:shown])} and {more} more"

    def _no_exp_translation_key(self, key: str) -> str:
        """The `_no_exp` key for a quest reward with no exp.

        Without a `_no_exp` translation, the plain one is used with its bracketed `{expPercent}` part
        removed (kept under the `_no_exp` key until the strings reload). If the percentage can't be
        removed, the key has no translation, so the game's own text is sent.
        """
        no_exp = no_exp_key(key)
        if no_exp not in self.rfloc.translated_strings:
            stripped = [without_exp_percent(s) for s in self.rfloc.translated_strings[key].strings]
            if None in stripped:
                return no_exp
            self.rfloc.translated_strings[no_exp] = TranslatedString(no_exp, stripped)
        return no_exp

    def _translation_uses(self, key: str, arg: str) -> bool:
        """Whether any translation for this key mentions the argument, so it's worth working out."""
        translation = self.rfloc.translated_strings.get(key)
        return translation is not None and any(arg in s for s in translation.strings)

    async def record_character(
        self, 
        char_id: str, 
        username: str, 
        twitch_id: int, 
        name_tag_color: str = None,
        display_name: str = None
    ):
        async with get_async_session() as session:
            if name_tag_color and len(name_tag_color) != 7:
                name_tag_color = None
            user, character = await db_utils.record_character_and_user(
                session=session,
                character_id=char_id,
                twitch_id=twitch_id,
                user_name=username,
                name_tag_color=name_tag_color,
                display_name=display_name
            )


    async def build_sender_from_character_id(self, char_id: str, session: AsyncSession = None, default_username: str = None) -> Optional[Dict[str, Any]]:
        """
        Build a Sender dictionary from a character ID by looking up user and character data.
        
        Args:
            char_id: The character ID to look up
            session: Optional database session to use. If not provided, a new session will be created.
            default_username: Default username to use if not found in the database
            
        Returns:
            Dictionary suitable for SenderBuilder or None if character not found
        """
        async def _build_sender(session: AsyncSession):
            result = await session.execute(
                select(Character, User)
                .where(Character.id == char_id)
                .join(User, Character.twitch_id == User.twitch_id, isouter=True)
            )
            row = result.one_or_none()
            
            if not row:
                if default_username:
                    return SenderBuilder(
                        username=default_username,
                        display_name=default_username,
                        platform_id=""
                    ).build()
                return None
                
            character, user = row
            username = default_username or character.id  # Fallback to character ID if no default provided
            display_name = user.display_name if user and user.display_name else username
            platform, platform_id = TWITCH, str(character.twitch_id) if character.twitch_id else ""
            kick = kick_id_of(character.twitch_id)
            if kick is None and self.on_kick and not self.on_twitch and self.identities is not None:
                kick = self.identities.kick_id_for(character.twitch_id)
            if kick is not None:
                # A Twitch town's game has no Kick users, so it goes by the name
                platform, platform_id = (KICK, str(kick)) if self.on_kick else (TWITCH, "")

            return SenderBuilder(
                username=username,
                display_name=display_name,
                platform=platform,
                platform_id=platform_id,
                color=user.name_tag_color if user else None,
            ).build()
            
        if session is not None:
            return await _build_sender(session)
            
        async with get_async_session() as session:
            return await _build_sender(session)

    async def record_user(
        self, 
        twitch_id: int, 
        user_name: str, 
        name_tag_color: str,
        display_name: Optional[str] = None
    ):
        async with get_async_session() as session:
            await db_utils.record_user(
                session=session,
                user_name=user_name,
                name_tag_color=name_tag_color,
                twitch_id=twitch_id,
                display_name=display_name
            )

    async def record_sender_data(self, sender_json: dict):
        async with get_async_session() as session:
            await db_utils.record_sender_data(session, "twitch", self.channel_id, sender_json)

    async def record_kick_sender_data(self, sender_json: dict):
        try:
            async with get_async_session() as session:
                await db_utils.record_kick_sender_data(session, self.channel_id, sender_json)
        except Exception:
            logger.warning(f"{self.channel_name}: couldn't save a Kick chatter's sender data", exc_info=True)

    async def get_sender_data(self, user_name: str):
        """What the game should be told about a chatter of this town. Never a Twitch chatter in a Kick
        town, nor the other way around, and without ids when it isn't clear whose the name is."""
        seen = self.platform_senders.get(user_name.lower())
        if seen is None or self.on_twitch:
            async with get_async_session() as session:
                seen = await db_utils.get_formatted_sender_data(
                    session, self.channel_id, user_name, platforms=self.link.platforms,
                )
        if self.on_twitch and (seen.get("Platform") or "").lower() != KICK:
            return seen
        return {**seen, "IsBroadcaster": False, "IsModerator": False}

    async def send_split_msgs(self, message: RavenfallMessage, msgs: list[str]):
        for msg in msgs:
            message['Format'] = msg
            message['Args'] = []
            await self.link.send_to_ravenbot(json.dumps(message))
            await asyncio.sleep(0.1)

    async def get_town_boost(self) -> List[TownBoost] | None:
        village: Village = await self.get_query("select * from village")
        if not village:
            return []
        boost = parse_boost(village['boost'])
        if boost is None:
            return []
        boost_stat, boost_value = boost
        return [TownBoost(boost_stat, boost_value/100)]
    
    async def monitor_ravenfall_command(
        self,
        *,
        message: TownMessage | None = None,
        content: str | None = None,
    ):
        if message is not None and message.platform == KICK and not self.link.hosted:
            return  # our own RavenBot doesn't read Kick
        if message is None:
            content = content  # this is here because of typing yes
        else:
            content = filter_text(message.text)
        prefix = next((p for p in self.ravenbot_prefixes if content.startswith(p)), None)
        if not prefix:
            return

        parts = content[len(prefix):].strip().split(maxsplit=1)
        if not parts:  # If there's no command after prefix
            return
            
        command = parts[0].lower()
        timeout = COMMAND_TIMEOUTS.get(command)
        is_monitored_command = timeout is not None
        if not is_monitored_command:
            return
        if self.sub_event == RFChannelSubEvent.DUNGEON_PREPARE:
            await asyncio.sleep(0.5)
            dungeon = self.dungeon
            if (message is not None) and eventinfo.gate_loading(dungeon):
                await self._respond(message, "(Loading) Game is busy loading a new gate... (Use !event to check progress)")
            elif (message is not None) and dungeon and dungeon['enemies'] < 48:
                await self._respond(message, f"(Loading) Game is busy preparing a new dungeon... ({dungeon['enemies']}/49) (Use !event to check progress)")
        else:
            if message is None:
                resend_text = content
            else:
                resend_text = message.text if message.is_bot else None
            self.monitor_ravenbot_response(command, timeout=timeout, resend_text=resend_text)

    async def _respond(self, message: TownMessage, text: str) -> None:
        if message.respond is not None:
            await message.respond(text)
        else:
            await self.send_chat_message(text, reply_id=message.id, ignore_error=True)
                        
    async def wait_for_ravenbot_command(self, command: str, timeout: float = 10.0) -> Optional[RavenBotMessage]:
        return await self.ravenbot_waiter.wait_for_command(command, timeout=timeout)
        
    async def wait_for_ravenfall_format(self, format_str: str, timeout: float = 10.0) -> Optional[RavenfallMessage]:
        return await self.ravenfall_waiter.wait_for_format_match(format_str, timeout=timeout)

    async def get_player(self, name: str, **freshness) -> Player | None:
        """The player with this name, {} if they aren't in the town, or None if the query failed.

        It comes from the `players` table, shared with every other caller: the game
        reads every row for `where name =` anyway. `freshness` is `get_query`'s.
        """
        players = await self.get_players(**freshness)
        if players is None:
            return None
        wanted = name.casefold()
        return next((p for p in players if str(p.get('name', '')).casefold() == wanted), {})

    async def get_players(self, **freshness) -> List[Player] | None:
        """Every player in town as a list, or None if the query failed."""
        return _player_rows(await self.get_query("select * from players", **freshness))

    def cached_players(self) -> List[Player] | None:
        """The town's last `players` answer, however old, without asking the game. None if there is none."""
        answer = self.game_query.cached("select * from players")
        return _player_rows(answer.value) if answer is not None and answer.ok else None

    @property
    def game_query(self) -> TownQuery:
        """This town's query layer: shared, cached and paced queries (bot/clients/townquery.py)."""
        town_query = self.__dict__.get('_game_query')
        if town_query is None or town_query.client is not self.query_client:
            town_query = TownQuery(self.query_client, self.channel_name, paused=self._queries_paused)
            self._game_query = town_query
        return town_query

    def _queries_paused(self) -> bool:
        """While the game restarts or is shut down, only essential queries (login and health checks) go out."""
        if self.channel_restart_lock.locked():
            return True
        return self in self.manager.town_shutdown.held

    async def get_query(
        self,
        query: str,
        timeout: float | None = None,
        suppress_timeout_error: bool = False,
        *,
        max_age: float | None = None,
        newer_than: float | None = None,
        fresh: bool = False,
        essential: bool = False,
    ) -> Any:
        """A query's result, or None if it failed or wasn't sent.

        Queries go through `game_query`, which shares them between callers, keeps
        answers for a few seconds and sends one at a time. By default an answer up
        to the table's age limit will do; `fresh` asks for a request sent after the
        call, `newer_than` for one sent after that time.monotonic(), `max_age` sets
        the limit. `essential` queries (health and login checks) go out while the
        town restarts or doesn't answer. `timeout` is how long to wait at most.
        """
        freshness = dict(max_age=max_age, newer_than=newer_than, fresh=fresh, essential=essential)
        if match := _PLAYER_BY_NAME.fullmatch(normalize_query(query)):
            return await self.get_player(
                match[1], timeout=timeout, suppress_timeout_error=suppress_timeout_error, **freshness
            )
        return await self.game_query.get(
            query, timeout=timeout, suppress_timeout_error=suppress_timeout_error, **freshness
        )

    async def get_one_row(
        self, table: str, timeout: float | None = None, suppress_timeout_error: bool = False, **freshness
    ) -> dict | None:
        """The row of a one-row table, which the game may send alone or in a list."""
        row = await self.get_query(f"select * from {table}", timeout, suppress_timeout_error, **freshness)
        if isinstance(row, list):
            row = row[0] if row else None
        return row if isinstance(row, dict) else None

    async def get_tower(self) -> TowerInfo | None:
        """The stream's tower climb (v0.9.8.3a), or None."""
        return await self.get_one_row("tower")

    @property
    def has_mangrove_table(self) -> bool:
        """Whether the town's game has the `mangrove` table (v0.9.8.4a). Older games answer it with an error."""
        return version_at_least(self.game_version, "0.9.8.4")

    async def get_mangrove(self, timeout: float | None = None, **freshness) -> MangroveInfo | None:
        """The banana island (v0.9.8.4a): its pile, pirate raid and treasure hunt. None on older games."""
        if not self.has_mangrove_table:
            return None
        return await self.get_one_row("mangrove", timeout, suppress_timeout_error=True, **freshness)

    async def mangrove_event(self) -> str:
        """A pirate raid or treasure hunt on the banana island, which a restart would lose, else "".

        Read when asked (while a restart counts down, and for `!event`); the
        routines don't poll it, though `/p/<town>` reads it while someone watches.
        """
        if self.is_restarting():
            return ""
        # A short wait: a restart's countdown asks every 2 s, and a frozen game
        # shouldn't hold it up.
        return eventinfo.mangrove_event(await self.get_mangrove(timeout=MANGROVE_EVENT_TIMEOUT))

    async def get_ravebridge(self) -> dict | None:
        """Ravebridge (v0.9.8.3a): active, players, hero, secondsleft. None on older games."""
        if not self.has_new_query_tables:
            return None
        return await self.get_one_row("ravebridge")

    def tower_boss_attempt(self) -> bool:
        """Whether a tower boss countdown, fight or boss rush is under way, which a restart would lose."""
        return eventinfo.tower_boss_attempt(self.tower) or self.tower_rush_running()

    def tower_rush_running(self) -> bool:
        """Whether a v0.9.8.4a tower boss rush is on, from its chat messages (the queries don't say)."""
        seen = getattr(self, "tower_rush_seen_at", None)
        if seen is None:
            return False
        if time.monotonic() - seen > eventinfo.TOWER_RUSH_IDLE_SECONDS:
            self.tower_rush_seen_at = None
            return False
        return True

    async def get_extra_event_texts(self) -> list[str]:
        """What `!event` adds after the gate or break: the tower climb and Ravebridge (v0.9.8.3a),
        and the banana island's pirate raid and treasure hunt (v0.9.8.4a)."""
        texts = [eventinfo.tower_text(self.tower)]
        if self.has_new_query_tables and not self.is_restarting():
            texts.append(eventinfo.ravebridge_text(await self.get_ravebridge()))
        if self.has_mangrove_table and not self.is_restarting():
            texts.extend(eventinfo.mangrove_texts(await self.get_mangrove()))
        return [t for t in texts if t]

    def _ravenbot_is_muted(self):
        if not self.manager.middleman_enabled:
            return False
        return not self.link.game_connected(self.middleman_connection_status)

    async def update_boost(self):
        village: Village = await self.get_query("select * from village")
        if village is None:
            return False
        boost = parse_boost(village['boost'])
        if boost is None:
            return True
        boost_stat, _ = boost
        await self.set_town_boost(boost_stat)
        return True

    @routine(delta=timedelta(seconds=MULTIPLIER_POLL_SECONDS), max_attempts=99999)
    async def update_mult_routine(self):
        if self.channel_restart_lock.locked():
            async with self.channel_restart_lock:
                return
        multiplier: GameMultiplier = await self.get_query("select * from multiplier")
        if not multiplier:
            return
        self.multiplier = multiplier
        if not self.current_mult:
            self.current_mult = multiplier['multiplier']
        if multiplier['multiplier'] > self.current_mult:
            msg = f"{multiplier['eventname']} increased the multiplier to {int(multiplier['multiplier'])}x, ending in {format_seconds(multiplier['timeleft'], TimeSize.MEDIUM_SPACES)}!"
            duration = multiplier.get('duration') or 0
            if duration > 0:
                percent = max(0, min(100, round(multiplier['timeleft'] / duration * 100)))
                msg += f" ({percent}%)"
            await self.send_chat_message(msg)
        elif multiplier['multiplier'] < self.current_mult and multiplier['multiplier'] == 1:
            msg = self.rfloc.s("The exp multiplier has expired.")
            await self.send_chat_message(msg)
        
        self.current_mult = multiplier['multiplier']

    @routine(delta=timedelta(seconds=EVENTS_POLL_SECONDS), wait_first=True, max_attempts=99999)
    async def update_events_routine(self):
        if self.channel_restart_lock.locked():
            self.event_text = "Ravenfall is restarting..."
            self.dungeon = None
            self.raid = None
            self.notified_counts.clear()  # a restarted game counts from 0 again
            self.tower = None
            async with self.channel_restart_lock:
                return
        queried_at = time.monotonic()
        # Fresh, since events_answered_at says when they were read. Other
        # callers share these answers.
        dungeon: Dungeon = await self.get_query("select * from dungeon", fresh=True)
        raid: Raid = await self.get_query("select * from raid", fresh=True)
        # The game answers no queries while it loads a dungeon or fills a
        # gate's wave, and then the event below would read as none whatever is
        # going on. For a while the last answered event is kept instead, its
        # rows too, so the gap doesn't end the event and start it again.
        self.events_known = dungeon is not None and raid is not None
        if (
            not self.events_known
            and self.sub_event != RFChannelSubEvent.NONE
            and queried_at - self.events_answered_at < EVENT_UNKNOWN_GRACE_SECONDS
        ):
            return
        self.dungeon = dungeon
        self.raid = raid
        if self.events_known:
            self.events_answered_at = queried_at
        if isinstance(dungeon, dict):
            self.has_new_query_tables = 'isgate' in dungeon
        self.tower = await self.get_tower() if self.has_new_query_tables else None

        old_sub_event = self.sub_event

        event_text = "No active event."
        event = RFChannelEvent.NONE
        sub_event = RFChannelSubEvent.NONE
        info = self.event_info
        if eventinfo.gate_loading(dungeon):
            # Its place has no enemies until it has loaded (v0.9.8.3a).
            event_text = eventinfo.gate_loading_text(info.gate, dungeon)
            event = RFChannelEvent.DUNGEON
            sub_event = RFChannelSubEvent.DUNGEON_PREPARE
        elif dungeon and dungeon.get('enemies'):
            dungeon_name = "DUNGEON"
            if dungeon.get("name", None):
                dungeon_name = f"DUNGEON: {dungeon['name']}"
            # v0.9.8 gates: what the text says about the gate comes from its
            # announcements, and from v0.9.8.3a also from the query's gate
            # columns (eventinfo).
            is_gate = info.is_gate(dungeon)

            if not dungeon['started']:
                boss_health = dungeon['boss']['health']
                if is_gate:
                    event_text = eventinfo.gate_waiting_text(info.gate, dungeon)
                    event = RFChannelEvent.DUNGEON
                    sub_event = RFChannelSubEvent.DUNGEON_READY
                elif boss_health > 0:
                    self.max_dungeon_hp = boss_health
                    time_starting = format_seconds(dungeon['secondsuntilstart'])
                    event_text = (
                        f"{dungeon_name} starting in {time_starting} – "
                        f"Boss HP: {boss_health:,} – "
                        f"Enemies: {dungeon['enemies']:,} – "
                        f"Players: {dungeon['players']:,}"
                    )
                    event = RFChannelEvent.DUNGEON
                    sub_event = RFChannelSubEvent.DUNGEON_READY
                else:
                    event_text = (
                        f"{dungeon_name} is being prepared... – "
                        f"Enemies: {dungeon['enemies']:,}/49"
                    )
                    event = RFChannelEvent.DUNGEON
                    sub_event = RFChannelSubEvent.DUNGEON_PREPARE
            elif is_gate:
                event_text = eventinfo.gate_running_text(info.gate, dungeon, MAX_DUNGEON_LENGTH)
                event = RFChannelEvent.DUNGEON
                if 'inbossfight' in dungeon:
                    guardian = bool(dungeon['inbossfight'])  # v0.9.8.3a
                elif info.gate is not None:
                    # The alive count is 0 between waves too: the guardian's
                    # announcement says when its fight begins.
                    guardian = info.gate.guardian_phase
                else:
                    guardian = dungeon['enemiesalive'] == 0
                sub_event = RFChannelSubEvent.DUNGEON_BOSS if guardian else RFChannelSubEvent.DUNGEON_STARTED
            else:
                boss_health = dungeon['boss']['health']
                if boss_health > 0 and (dungeon['enemiesalive'] > 0 or self.max_dungeon_hp < boss_health):
                    self.max_dungeon_hp = boss_health
                boss_max_hp = max(1, self.max_dungeon_hp)
                event_text = (
                    f"{dungeon_name} – "
                    f"Boss HP: {boss_health:,}/{boss_max_hp:,} "
                    f"({boss_health/boss_max_hp:.1%}) – "
                    f"Enemies: {dungeon['enemiesalive']:,}/{dungeon['enemies']:,} – "
                    f"Players: {dungeon['playersalive']:,}/{dungeon['players']:,} – "
                    f"Elapsed time: {format_seconds(dungeon['elapsed'])} – "
                    f"Time limit: {format_seconds(MAX_DUNGEON_LENGTH)}"
                )
                event = RFChannelEvent.DUNGEON
                if dungeon['enemiesalive'] > 0:
                    sub_event = RFChannelSubEvent.DUNGEON_STARTED
                else:
                    sub_event = RFChannelSubEvent.DUNGEON_BOSS
        elif raid and raid['started']:
            # v0.9.8 breaks: before v0.9.8.3a a break's guardian was not in the
            # boss columns, which read 0 while it stood, so started alone says
            # a raid is on.
            boss = raid['boss']
            if info.is_break(raid):
                event_text = eventinfo.break_running_text(info.brk, raid)
            else:
                event_text = (
                    "RAID – "
                    f"Boss HP: {boss['health']:,}/{boss['maxhealth']:,} "
                    f"({boss['health']/max(1, boss['maxhealth']):.1%}) – "
                    f"Players: {raid['players']:,} – "
                    f"Time left: {format_seconds(raid['timeleft'])}"
                )
            event = RFChannelEvent.RAID
            sub_event = RFChannelSubEvent.RAID
        # A gate or break the town has left behind is forgotten. Announcements
        # come before the query shows the event, so only an event that was seen
        # and is now gone clears them.
        if sub_event in DUNGEON_SUB_EVENTS:
            self.loot_event = lootlog.GATE if eventinfo.gate_loading(dungeon) or info.is_gate(dungeon) else lootlog.DUNGEON
        elif sub_event == RFChannelSubEvent.RAID:
            self.loot_event = lootlog.BREAK if info.is_break(raid) else lootlog.RAID
        if old_sub_event in DUNGEON_SUB_EVENTS and sub_event not in DUNGEON_SUB_EVENTS:
            info.clear_gate()
        if old_sub_event == RFChannelSubEvent.RAID and sub_event != RFChannelSubEvent.RAID:
            info.clear_break()
        self.event_text = event_text
        self.event = event
        self.sub_event = sub_event
        if not self.update_events_routine_first_iteration:
            asyncio.create_task(self.game_event_notification(sub_event, old_sub_event))
            asyncio.create_task(self.game_event_muted_ravenbot_notification(sub_event, old_sub_event))
        asyncio.create_task(self.game_event_wake_ravenbot(sub_event))
        asyncio.create_task(self.game_event_fetch_auto_raids(old_sub_event, sub_event))
        
        self.update_events_routine_first_iteration = False
    
    @routine(delta=timedelta(seconds=46), max_attempts=99999)
    async def town_level_notification_routine(self):
        if not self.town_level_notifications:
            return
        if self.channel_restart_lock.locked():
            async with self.channel_restart_lock:
                return

        village: Village = await self.get_query("select * from village")
        if not village:
            return

        if village['level'] == self.town_level:
            return
        
        old_town_level = self.town_level
        self.town_level = village['level']

        if old_town_level <= 1 or self.town_level <= old_town_level:
            return

        if self.town_level % 10 == 0:
            await self.update_boost()
            await asyncio.sleep(10)

        await self.send_chat_message(
            f"🎉 Town level is now {self.town_level}!"
        )
        

    def first_notification(self, kind: str, row: Mapping[str, Any] | None) -> bool:
        """Whether this `kind` of notification is new for the event in `row`, and marks it sent.

        Events are told apart by the game's `count` (0 for a game's first). A
        row without one is always new.
        """
        count = (row or {}).get("count")
        if count is None:
            return True
        if self.notified_counts.get(kind) == count:
            return False
        self.notified_counts[kind] = count
        return True

    async def joined_event_row(self, table: str, kind: str, seen_at: float, fallback: Mapping[str, Any]) -> Mapping[str, Any]:
        """The `raid` or `dungeon` row once the game's auto joiners are in it.

        Waits for the game's auto join announcement (up to
        `AUTOJOIN_ANNOUNCE_WAIT` after `seen_at`, when the event was seen), then
        asks again. `fallback` (the row that showed the event) if that fails or
        the event is gone.
        """
        deadline = seen_at + AUTOJOIN_ANNOUNCE_WAIT
        while (
            self.autojoin_done_at.get(kind, float("-inf")) < seen_at - AUTOJOIN_ANNOUNCE_WINDOW
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.25)
        row = await self.get_one_row(table, fresh=True, suppress_timeout_error=True)
        if not row or not row.get("players") or row.get("count") != fallback.get("count"):
            return fallback
        if kind == autojoinrefund.RAID and not row.get("started"):
            return fallback
        return row

    async def game_event_notification(self, sub_event: RFChannelSubEvent, old_sub_event: RFChannelSubEvent):
        if self.event_notifications:
            if old_sub_event != RFChannelSubEvent.RAID and sub_event == RFChannelSubEvent.RAID:
                seen_at = time.monotonic()
                await asyncio.sleep(2)
                if not self.raid or not self.first_notification("raid_start", self.raid):
                    return
                if self.event_info.is_break(self.raid):
                    raid = await self.joined_event_row("raid", autojoinrefund.RAID, seen_at, self.raid)
                    msg = eventinfo.break_start_notification(self.event_info.brk, raid)
                else:
                    msg = (
                        f"RAID – "
                        f"Boss HP: {self.raid['boss']['health']:,} "
                    )
                await self.send_chat_message(msg)
            elif old_sub_event != RFChannelSubEvent.DUNGEON_STARTED and sub_event == RFChannelSubEvent.DUNGEON_STARTED:
                await asyncio.sleep(2)
                if not self.dungeon or not self.first_notification("dungeon_start", self.dungeon):
                    return
                if self.event_info.is_gate(self.dungeon):
                    msg = eventinfo.gate_start_notification(self.event_info.gate, self.dungeon)
                else:
                    msg = (
                        f"DUNGEON – "
                        f"Boss HP: {self.max_dungeon_hp:,} – "
                        f"Enemies: {self.dungeon['enemies']:,} – "
                        f"Players: {self.dungeon['players']:,}"
                    )
                await self.send_chat_message(msg)

    async def game_event_muted_ravenbot_notification(self, sub_event: RFChannelSubEvent, old_sub_event: RFChannelSubEvent):
        if old_sub_event != RFChannelSubEvent.DUNGEON_READY and sub_event == RFChannelSubEvent.DUNGEON_READY:
            seen_at = time.monotonic()
            await asyncio.sleep(2)
            if not self.dungeon or not self.first_notification("dungeon_ready", self.dungeon):
                return
            dungeon = await self.joined_event_row("dungeon", autojoinrefund.DUNGEON, seen_at, self.dungeon)
            if self.event_info.is_gate(dungeon):
                await self.send_chat_message(eventinfo.gate_available_message(self.event_info.gate, dungeon))
                return
            players = dungeon['players']
            dungeon_name = dungeon['name']
            if not dungeon_name:
                dungeon_name = "A dungeon"
            if players == 0:
                await self.send_chat_message(f"{dungeon_name} is available!")
            else:
                await self.send_chat_message(f"{dungeon_name} is available! {utils.pl2(players, 'player has', 'players have')} joined.")
        elif old_sub_event != RFChannelSubEvent.RAID and sub_event == RFChannelSubEvent.RAID:
            seen_at = time.monotonic()
            await asyncio.sleep(2)
            if not self.raid or not self.first_notification("raid_ready", self.raid):
                return
            is_break = self.event_info.is_break(self.raid)
            if self.event_notifications and is_break:
                return  # the break's notification already says who joined
            raid = await self.joined_event_row("raid", autojoinrefund.RAID, seen_at, self.raid)
            players = raid['players']
            if self.event_notifications:
                if players > 0:
                    await self.send_chat_message(f"{utils.pl2(players, 'player has', 'players have')} joined the raid.")
            else:
                if not is_break:
                    if players == 0:
                        await self.send_chat_message(f"A level {raid['boss']['combatlevel']} raid is available!")
                    else:
                        await self.send_chat_message(f"A level {raid['boss']['combatlevel']} raid is available! {utils.pl2(players, 'player has', 'players have')} joined.")
                else:
                    # A v0.9.8 break: the game's own break announce is blocked
                    # like the classic one, so the bot says it instead.
                    await self.send_chat_message(eventinfo.break_available_message(self.event_info.brk, raid))

    async def game_event_wake_ravenbot(self, sub_event: RFChannelSubEvent):
        if self.manager.middleman_power_saving and self.manager.middleman_connected:
            if sub_event == RFChannelSubEvent.DUNGEON_BOSS:
                await self.link.ensure_connected(60)
            if sub_event == RFChannelSubEvent.RAID and self.raid['players'] > 0:
                await self.link.ensure_connected(60)

    @routine(delta=timedelta(seconds=30), wait_first=True, max_attempts=99999)
    async def dungeon_killswitch_routine(self):
        if not self.sub_event in (RFChannelSubEvent.DUNGEON_STARTED, RFChannelSubEvent.DUNGEON_BOSS):
            return
        if not self.dungeon:
            return
        if self.dungeon.get('elapsed', 0) > MAX_DUNGEON_LENGTH:
            await self.run_streamer_command("dungeon stop", "dungeon_stop")

    @routine(delta=timedelta(hours=5), wait_first=True, max_attempts=99999)
    async def backup_state_data_routine(self, instant: bool = True):
        while self.channel_restart_lock.locked() or self.channel_post_restart_lock.locked():
            await asyncio.sleep(5)
        locked_global_resync = False
        if self.manager.ravennest_is_online:
            if not instant:
                await self.manager.global_resync_lock.acquire()
                locked_global_resync = True
            try:
                await self.relog_helper()
            except Exception as e:
                if locked_global_resync:
                    self.manager.global_resync_lock.release()
                raise e
            await asyncio.sleep(15)
        try:
            settings = get_settings()
            await backup_file_with_date_async(
                f"{settings.ravenfall_sandboxed_folder.replace('{box}', self.sandboxie_box).rstrip('\\/')}\\state-data.json",
                # int() so that an unset value fails here and is logged below, rather than keeping every backup
                int(settings.state_data_backup_retention_count)
            )
            logger.info(f"Backed up state data for {self.channel_name}")
        except Exception as e:
            logger.error(f"Failed to backup state data for {self.channel_name}: {e}")
        finally:
            if locked_global_resync:
                await asyncio.sleep(60 - 15)
                self.manager.global_resync_lock.release()

    @routine(delta=timedelta(seconds=1), max_attempts=99999)
    async def update_middleman_connection_status_routine(self):
        conn_status = None
        if self.manager.middleman_connected:
            conn_status, err = await self.link.status()
        if conn_status is None:
            if self.manager.middleman_enabled:
                self.middleman_connection_status = middleman.ConnectionStatus(
                    connection_id=self.middleman_connection_id,
                    client_connected=False,
                    server_connected=False,
                )
            else:
                self.middleman_connection_status = middleman.ConnectionStatus(
                    connection_id=self.middleman_connection_id,
                    client_connected=True,
                    server_connected=True,
                )
            return
        self.middleman_connection_status = conn_status

    async def first_time_joiner(self, msg: TownMessage):
        if not self.welcome_message:
            return
        cd = self.cooldowns.scoped(
            "first_time_joiner",
            CooldownBucket(rate=1, per=10)
        )
        if cd.is_rate_limited():
            return
        await asyncio.sleep(3)
        boost = await self.get_town_boost()
        if not boost:
            logger.warning(f"No town boost to welcome {msg.login} with in {self.channel_name}")
            return
        welcome_msg = self.welcome_message.format_map({
            "townSkillLower": boost[0].skill.lower(),
            "townSkill": boost[0].skill,
            "userName": msg.login,
            "userDisplayName": msg.display_name
        })
        await self.send_chat_message(welcome_msg)
        cd.update_rate_limit()
        
    async def get_stream_quest_reply(self) -> dict | None:
        """The game's reply to `!quest stream`, or None if it didn't answer.

        The reply goes to the bot alone, so this doesn't show in chat.
        """
        sender = SenderBuilder(
            username=self.channel_name,
            platform_id=self.channel_id,
            is_broadcaster=True,
        ).build()
        response = await self.link.send_to_game_and_wait(
            RavenBotTemplates.stream_quest_status(sender),
            timeout=10,
        )
        if not response.get('responses'):
            quest_logger.info(f"{self.channel_name}: no reply from the game: {response}")
            return None
        return response['responses'][0]

    def save_stream_quest_offers(self, offers: list[StreamQuestOffer]):
        """The game won't name the offers while a quest runs, so the town keeps today's."""
        self.saved_stream_quest_offers = offers
        self.saved_stream_quest_offers_day = datetime.now(timezone.utc).date()

    def get_saved_stream_quest_offers(self) -> list[StreamQuestOffer]:
        if self.saved_stream_quest_offers_day != datetime.now(timezone.utc).date():
            return []
        return self.saved_stream_quest_offers

    async def read_running_stream_quest(self) -> tuple[bool, RunningQuest | None]:
        """Whether the `streamquest` table (v0.9.8.3a) answered, and the running quest in it.

        (False, None) on older games, when the game didn't answer, and when the row is
        out of date. The game refreshes the table only from its quest window's tick or a
        `!quest stream`, so a quest the server has ended can stay in it with 0 min left.
        Asking `!quest stream` then gives the truth and refreshes the table.
        """
        if not self.has_new_query_tables:
            return False, None
        rows = await self.get_query("select * from streamquest", suppress_timeout_error=True)
        if isinstance(rows, list):
            rows = rows[0] if rows else {}
        if not isinstance(rows, dict):
            return False, None
        running = parse_running_row(rows)
        if running is not None and running.minutes_left == 0:
            return False, None
        return True, running

    async def read_bounties(self) -> list[Bounty] | None:
        """The streamer's open bounties (v0.9.8.3a), or None on older games or if the game didn't answer."""
        if not self.has_new_query_tables:
            return None
        rows = await self.get_query("select * from bounties", suppress_timeout_error=True)
        if rows is None:
            return None
        return parse_bounties(rows)

    async def read_stream_quests(self) -> tuple[list[StreamQuestOffer], RunningQuest | None] | None:
        """Today's offers and the running quest, or None if the game didn't answer.

        While a quest runs the game names only that quest, so the offers are the ones
        saved earlier today, if any. A running quest is read from the query
        (v0.9.8.3a) when it can be, without asking the game in chat.
        """
        answered, running = await self.read_running_stream_quest()
        if answered and running is not None:
            return self.get_saved_stream_quest_offers(), running
        reply = await self.get_stream_quest_reply()
        if reply is None:
            return None
        offers = parse_offers(reply)
        if offers:
            self.save_stream_quest_offers(offers)
            return offers, None
        running = None
        match = self.rfloc.identify_string(reply.get('Format') or '')
        if match is not None and match.key == QUEST_STATUS_KEY:
            running = parse_running(reply)
        if running is None and "{offers}" in (reply.get('Format') or ''):
            # The game has no offers left today
            return [], None
        return self.get_saved_stream_quest_offers(), running

    def count_scroll_uses(self) -> int:
        """Raid and dungeon scrolls used in the town over the last 15 minutes."""
        since = time.time() - SCROLL_USE_WINDOW_SECONDS
        return sum(1 for used in list(self.scroll_uses) if used >= since)

    async def measure_levels_per_minute(self) -> float | None:
        """The levels the town gained per minute over the last hour, read back from Prometheus.

        Only whole levels count: the exporter has no experience towards the next one.
        """
        query = 'sum(increase(rf_player_stat_base_level{session="%s"}[%ds]))' % (
            self.channel_name, STREAM_QUEST_LEVEL_WINDOW_SECONDS,
        )
        try:
            result = await get_prometheus_instant(query)
            if not result:
                return None
            gained = float(result[0]["value"][1])
        except Exception as e:
            quest_logger.info(f"{self.channel_name}: couldn't read levels from Prometheus: {e!r}")
            return None
        if gained != gained:  # NaN
            return None
        return max(0.0, gained) * 60 / STREAM_QUEST_LEVEL_WINDOW_SECONDS

    @routine(delta=timedelta(seconds=1), wait_first=True, max_attempts=99999)
    async def stream_quest_routine(self):
        """Starts the offer the town is most likely to finish, if it should finish one in time.

        It checks once a minute, and a second after the game announces a quest's end.
        """
        if time.time() < self.next_stream_quest_check:
            return
        self.next_stream_quest_check = time.time() + STREAM_QUEST_CHECK_SECONDS
        try:
            await self.check_stream_quest()
        except Exception:
            quest_logger.exception(f"{self.channel_name}: stream quest check failed")

    async def check_stream_quest(self):
        """One check. `logs/streamquests.log` gets a line saying what it decided and why."""
        def skip(reason: str):
            quest_logger.info(f"{self.channel_name}: skipped, {reason}")

        if not self.auto_stream_quests:
            return skip("auto_stream_quests is off")
        if not self.manager.middleman_connected:
            return skip("the middleman isn't connected")
        if self._ravenbot_is_muted():
            return skip(
                f"connection {self.middleman_connection_id} has no game connected: "
                f"{self.middleman_connection_status}"
            )
        if self.channel_restart_lock.locked() or self._restart_is_imminent():
            return skip("the town is restarting")
        answered, running = await self.read_running_stream_quest()
        if answered and running is not None:
            quest_logger.info(f"{self.channel_name}: no offers to start, {describe_running(running)}")
            await self.review_running_quest(running, skip, confirmed=False)
            return
        reply = await self.get_stream_quest_reply()
        if reply is None:
            return
        offers = parse_offers(reply)
        if not offers:
            quest_logger.info(f"{self.channel_name}: no offers to start: {reply.get('Format')} {reply.get('Args')}")
            match = self.rfloc.identify_string(reply.get('Format') or '')
            if match is not None and match.key == QUEST_STATUS_KEY:
                await self.review_running_quest(parse_running(reply), skip)
            return
        self.save_stream_quest_offers(offers)
        town = await self.read_town_activity(offers, skip)
        if town is None:
            return
        best = pick_offer(offers, town)
        if best is None:
            return skip(f"no offer should finish in time: {describe_offers(offers, town)}")
        quest_logger.info(f"{self.channel_name}: starting {best.slot}: {describe_offers(offers, town)}")
        command = f"stream start {best.slot}"
        await self.run_streamer_command(f"quest {command}", "quest_command", command)

    async def read_town_activity(self, offers: list[StreamQuestOffer], skip) -> TownActivity | None:
        """What the estimates need for these offers. If some of it isn't available, `skip` says so."""
        rate = 0
        if any(offer.objective == LEVELS for offer in offers):
            rate = await self.measure_levels_per_minute()
            if rate is None:
                return skip("Prometheus had no level history to measure levels")
        players = await self.get_players()
        if not players:
            return skip("the town has no players or the player list wasn't available")
        raid_scrolls = dungeon_scrolls = 0
        if any(offer.objective in (RAID, DUNGEON) for offer in offers):
            try:
                scrolls = await self.manager.helper_source.scroll_counts(self.channel_id)
                raid_scrolls = scrolls.in_town('Raid Scroll')
                dungeon_scrolls = scrolls.in_town('Dungeon Scroll')
            except StockUnknown as e:
                return skip(f"the scroll counts weren't available: {e}")
        queue = list(self.scroll_queue)
        return TownActivity(
            players=players,
            levels_per_minute=rate,
            raid_scrolls=raid_scrolls,
            dungeon_scrolls=dungeon_scrolls,
            raids_queued=sum(1 for item in queue if item.scroll == ScrollType.RAID),
            dungeons_queued=sum(1 for item in queue if item.scroll == ScrollType.DUNGEON),
            scroll_uses=self.count_scroll_uses(),
        )

    async def review_running_quest(self, quest: RunningQuest, skip, confirmed: bool = True):
        """Stops a raid or dungeon quest nobody has answered for 15 minutes, if another offer would finish sooner.

        Otherwise it stays up to its time limit, for the game's own raids and dungeons.
        A quest read from the `streamquest` table isn't `confirmed`: the table can keep a
        quest the server already ended, so `!quest stream` checks it before the stop.
        """
        if quest.objective not in (RAID, DUNGEON):
            self.watched_stream_quest = None
            return
        now = time.time()
        watched = self.watched_stream_quest
        if watched is None or watched.text != quest.text or quest.progress > watched.progress:
            self.watched_stream_quest_answered_at = now
        self.watched_stream_quest = quest
        uses = list(self.scroll_uses)
        answered_at = max(self.watched_stream_quest_answered_at, uses[-1] if uses else 0)
        if now - answered_at <= SCROLL_USE_WINDOW_SECONDS:
            return
        offers = self.get_saved_stream_quest_offers()
        if not offers:
            return skip("kept the quest, no offers saved today to compare it with")
        town = await self.read_town_activity(offers, skip)
        if town is None:
            return
        waiting = f"{quest.text} needs about {natural_wait_minutes(quest):.0f} min more"
        faster = faster_offer(offers, quest, town)
        if faster is None:
            return skip(f"kept the quest, {waiting}, nothing beats that: {describe_offers(offers, town)}")
        if not confirmed:
            reply = await self.get_stream_quest_reply()
            if reply is None:
                return
            match = self.rfloc.identify_string(reply.get('Format') or '')
            if match is None or match.key != QUEST_STATUS_KEY or parse_running(reply).text != quest.text:
                self.watched_stream_quest = None
                return skip(
                    f"the streamquest table still had {quest.text}, but the game says otherwise: "
                    f"{reply.get('Format')} {reply.get('Args')}"
                )
        quest_logger.info(f"{self.channel_name}: stopping the quest, {waiting}, {faster.slot} is faster: {describe_offers(offers, town)}")
        await self.run_streamer_command("quest stream stop", "quest_command", "stream stop")

    @routine(delta=timedelta(seconds=1), max_attempts=99999)
    async def scroll_queue_routine(self):
        if self.update_events_routine_first_iteration:
            return
        if self.manager.game_updater.holding_scrolls or self in self.manager.town_shutdown.held:
            return
        if self.channel_restart_lock.locked():
            async with self.channel_restart_lock:
                pass
            return
        if self.channel_post_restart_lock.locked():
            async with self.channel_post_restart_lock:
                pass
            return
        if self._restart_is_imminent():
            return
        if self.event != RFChannelEvent.NONE:
            return
        if len(self.scroll_queue) == 0:
            self.scroll_queue_failures = 0
            self.scroll_helpers_absent = False
            return
        if not self.events_known:
            # The game isn't answering queries (it may be loading a dungeon), so
            # whether an event is on is unknown.
            return
        if time.monotonic() < self.scroll_queue_hold_until:
            return
        stock_name = ''
        name = ''
        command = ''
        expected_event = RFChannelEvent.NONE
        next_scroll = self.scroll_queue[0]
        if next_scroll.scroll == ScrollType.RAID:
            stock_name = 'Raid Scroll'
            name = 'raid'
            command = '?rs'
            expected_event = RFChannelEvent.RAID
        elif next_scroll.scroll == ScrollType.DUNGEON:
            stock_name = 'Dungeon Scroll'
            name = 'dungeon'
            command = '?ds'
            expected_event = RFChannelEvent.DUNGEON
        else:
            return
        try:
            scrolls = await self.manager.helper_source.scroll_counts(self.channel_id)
            stock = scrolls.in_town(stock_name)
        except StockUnknown as e:
            # Not the same as none left, so the entry stays and waits, however long it takes
            if not self.scroll_stock_unknown:
                logger.error(f"Failed to fetch scroll counts for {self.channel_name}, the queue waits: {e}")
            self.scroll_stock_unknown = True
            return
        self.scroll_stock_unknown = False
        if stock <= 0:
            await self._drop_scroll_none_left(next_scroll, name)
            return
        self.scroll_in_use = next_scroll
        try:
            if self.helper_commands == BOT:
                failure = await self._use_queued_scroll(next_scroll, name, expected_event)
                if failure is None:
                    return
            else:
                sent_at = time.monotonic()
                sent_wall = time.time()
                await send_multichat_command(command, "0", self.channel_name, self.channel_id, self.channel_name)
                for waited in range(1, SCROLL_USE_MAX_WAIT + 1):
                    await asyncio.sleep(1)
                    used = bool(self.scroll_uses) and self.scroll_uses[-1] >= sent_wall
                    if self.event == expected_event or used:
                        await self._finish_queued_scroll(next_scroll, expected_event)
                        return
                    if waited >= SCROLL_USE_WAIT and self.events_known and self.events_answered_at > sent_at:
                        break
                failure = f"Expected event {expected_event} did not occur"
        finally:
            self.scroll_in_use = None
        self.scroll_queue_failures += 1
        logger.warning(
            f"Scroll queue: {failure} "
            f"({self.scroll_queue_failures}/{MAX_SCROLL_QUEUE_FAILURES})"
        )
        if self.scroll_queue_failures >= MAX_SCROLL_QUEUE_FAILURES:
            self.scroll_queue_failures = 0
            refunded = len(self.scroll_queue)
            await self.remove_scrolls_from_queue(0)
            await self.send_chat_message(
                f"{utils.pl(refunded, 'scroll')} {utils.pl2(refunded, 'was', 'were', False)} refunded due to failures.",
                ignore_error=True
            )

    async def _use_queued_scroll(self, entry: QueuedScroll, name: str, expected_event: RFChannelEvent) -> str | None:
        """Has a helper use the scroll at the head of the queue, in a town whose helpers the bot commands.

        Returns why it couldn't be used, for the entry to stay and be tried again, or None when
        the entry is settled or waits for helpers that aren't in the game. One whose scroll may or may not be gone is never tried again: if
        the event doesn't show up in the end, the entry is refunded and chat is told.
        """
        kind = ScrollKind.RAID if expected_event == RFChannelEvent.RAID else ScrollKind.DUNGEON
        try:
            result = await self.manager.helper_actions.use_scroll(self, kind)
        except Exception:
            logger.error(f"{self.channel_name}: using a queued {name} scroll failed", exc_info=True)
            result = ScrollResult(ScrollOutcome.UNKNOWN)
        if result.outcome is ScrollOutcome.BLOCKED:
            self.scroll_queue_hold_until = time.monotonic() + SCROLL_BLOCKED_HOLD
            if not result.absent:
                self.scroll_helpers_absent = False
                return f"Couldn't use a {name} scroll: {result.message}"
            # Nothing was sent and they may come back, so the queue waits, however long it takes
            if not self.scroll_helpers_absent:
                self.scroll_helpers_absent = True
                logger.warning(f"{self.channel_name}: the scroll queue waits: {result.message}")
                await self.send_chat_message(
                    f"The helpers with a {name} scroll aren't in the game, so the scroll queue waits for them.",
                    ignore_error=True,
                )
            return None
        self.scroll_helpers_absent = False
        if result.outcome is ScrollOutcome.NONE_LEFT:
            await self._drop_scroll_none_left(entry, name)
        elif result.outcome is ScrollOutcome.USED or await self._event_comes(expected_event):
            await self._finish_queued_scroll(entry, expected_event)
            if result.outcome is ScrollOutcome.USED and result.message and not result.shown:
                await self.send_chat_message(result.message, ignore_error=True)
        else:
            logger.warning(f"{self.channel_name}: can't tell if a queued {name} scroll was used, not trying it again")
            self.scroll_queue_hold_until = time.monotonic() + SCROLL_USE_HOLD
            await self._drop_queued_scroll(
                entry, f"The game didn't say if a {name} scroll was used. Removed it from the queue{{refunded}}."
            )
        return None

    async def _event_comes(self, expected_event: RFChannelEvent) -> bool:
        """Waits until the game answers queries, to say whether an event is on. False if it restarts or never does."""
        since = time.monotonic()
        for _ in range(SCROLL_USE_MAX_WAIT):
            if self.event == expected_event:
                return True
            if self.is_restarting() or (self.events_known and self.events_answered_at > since):
                return False
            await asyncio.sleep(1)
        return False

    async def _finish_queued_scroll(self, entry: QueuedScroll, expected_event: RFChannelEvent) -> None:
        """Takes the head of the queue off, whose scroll was used."""
        if self.event != expected_event:
            # The game said it used a scroll before its queries show the event
            self.scroll_queue_hold_until = time.monotonic() + SCROLL_USE_HOLD
        self.scroll_queue_failures = 0
        self.scroll_queue.popleft()
        await self.save_scroll_queue(used=[entry])
        if entry.reward_id:
            await self._close_redemption(entry, TwitchCustomRewardRedemptionStatus.FULFILLED)

    async def _drop_scroll_none_left(self, entry: QueuedScroll, name: str) -> None:
        logger.warning(f"Out of {name} scrolls in {self.channel_name}, removing queue entry")
        await self._drop_queued_scroll(entry, f"Out of {name} scrolls! Removed one from the queue{{refunded}}.")

    async def _drop_queued_scroll(self, entry: QueuedScroll, message: str) -> None:
        """Takes the head of the queue off unused, refunds it, and says `message` in chat."""
        self.scroll_queue.popleft()
        await self._refund_scroll(entry)
        await self.save_scroll_queue(refunded=[entry])
        refunded = " and refunded it" if entry.reward_id or entry.credits_spent else ""
        await self.send_chat_message(message.format(refunded=refunded), ignore_error=True)

    def get_seconds_until_restart(self):
        if not (self.restart_task and (not self.restart_task.finished())):
            return 999999
        return self.restart_task.get_time_left()
    
    def is_restarting(self):
        return self.channel_restart_lock.locked()

    def _restart_is_imminent(self) -> bool:
        """Whether the restart warnings have begun.

        `restart_task` alone doesn't say this: the next scheduled restart is queued
        as soon as the last one is over, up to `restart_period` ahead.
        """
        return bool(
            self.restart_task
            and not self.restart_task.finished()
            and self.restart_task.get_time_left() < WARNING_MSG_TIMES[0][0] + 5
        )
        
    def get_scroll_queue_length(self):
        return len(self.scroll_queue)
    
    def get_scroll_count_in_queue(self, scroll: Literal['dungeon', 'raid']):
        scroll_id = ScrollType.NONE
        if scroll == 'dungeon':
            scroll_id = ScrollType.DUNGEON
        elif scroll == 'raid':
            scroll_id = ScrollType.RAID
        else:
            raise ValueError("Scroll must be 'dungeon' or 'raid")
        count = 0
        for item in self.scroll_queue:
            if item.scroll == scroll_id:
                count += 1
        return count
    
    async def add_scroll_to_queue(self, scroll: Literal['dungeon', 'raid'], redeem_ctx: TwitchRedemptionEvent | KickRedemptionEvent = None, user_id: str = None, credits_spent: int = 0):
        """Adds a scroll to the queue.

        Raises:
            OutOfStockError: The town doesn't have enough for the ones already in the queue and this one.
            StockUnknown: It can't be told whether it does.
        """
        scrolls = await self.manager.helper_source.scroll_counts(self.channel_id)
        stock = 0
        scroll_id = ScrollType.NONE
        if scroll == 'dungeon':
            stock = scrolls.town['Dungeon Scroll']
            scroll_id = ScrollType.DUNGEON
        elif scroll == 'raid':
            stock = scrolls.town['Raid Scroll']
            scroll_id = ScrollType.RAID
        else:
            raise ValueError("Scroll must be 'dungeon' or 'raid")
        amount_in_queue = self.get_scroll_count_in_queue(scroll)
        if amount_in_queue >= stock:
            if scrolls.unread:
                raise StockUnknown(f"{len(scrolls.unread)} helpers haven't been read yet")
            raise OutOfStockError(amount_in_queue, stock, f"Out of {scroll.capitalize()} scrolls!")
        if isinstance(redeem_ctx, KickRedemptionEvent):
            queue_obj = QueuedScroll(scroll_id, redeem_ctx.redeem_id, redeem_ctx.id, user_id, credits_spent, KICK)
            self.scroll_queue.append(queue_obj)
            try:
                await self.save_scroll_queue(redeemed=redeem_ctx)
            except BaseException:
                # It's refunded then
                self.scroll_queue = deque(x for x in self.scroll_queue if x is not queue_obj)
                raise
            return
        if redeem_ctx:
            queue_obj = QueuedScroll(scroll_id, redeem_ctx.data.reward.id, redeem_ctx.data.id, user_id, credits_spent)
        else:
            queue_obj = QueuedScroll(scroll_id, None, None, user_id, credits_spent)
        self.scroll_queue.append(queue_obj)
        await self.save_scroll_queue()
        
    async def remove_scrolls_from_queue(self, start_pos: int):
        """Refunds the queued scrolls from `start_pos` on, but for the one the queue routine is using."""
        removed: list[QueuedScroll] = []
        while len(self.scroll_queue) > start_pos and self.scroll_queue[-1] is not self.scroll_in_use:
            removed.append(self.scroll_queue.pop())
            await self._refund_scroll(removed[-1])
        await self.save_scroll_queue(refunded=removed)

    async def remove_refunded_scroll(self, redemption_id: str) -> bool:
        """Takes a scroll off the queue whose Kick redemption somebody refunded there. Whether it did.

        The one the queue routine is using stays.
        """
        removed = [
            item for item in self.scroll_queue
            if item.platform == KICK and item.reward_redemption_id == redemption_id and item is not self.scroll_in_use
        ]
        if not removed:
            return False
        self.scroll_queue = deque(item for item in self.scroll_queue if not any(item is r for r in removed))
        await self.save_scroll_queue(refunded=removed)
        return True

    async def refund_user_scrolls(self, user_id: str) -> list[QueuedScroll]:
        """Removes and refunds every queued scroll that `user_id` paid for.

        The scroll the queue routine is currently using is left alone.
        Returns the removed scrolls.
        """
        # A Kick user's id may have changed since they queued (bot/identity.py)
        user_id = current_user_id(user_id)
        removed = [
            item for item in self.scroll_queue
            if item.user_id is not None and current_user_id(item.user_id) == user_id
            and item is not self.scroll_in_use
        ]
        if not removed:
            return []
        kept = [item for item in self.scroll_queue if not any(item is r for r in removed)]
        self.scroll_queue.clear()
        self.scroll_queue.extend(kept)
        await self.save_scroll_queue()
        for item in removed:
            await self._refund_scroll(item)
        return removed

    async def _close_redemption(self, item: QueuedScroll, status: TwitchCustomRewardRedemptionStatus) -> None:
        """Marks the channel point redeem that paid for a scroll as used or refunded, if Twitch can be reached."""
        if item.platform == KICK:
            return  # `save_scroll_queue` does it
        twitch = self.twitch
        if twitch is None:
            logger.warning(
                f"{self.channel_name}: no Twitch login to mark a scroll redeem as {status.value}, "
                f"it stays in the channel's reward queue: {item}"
            )
            return
        try:
            await twitch.update_redemption_status(
                self.channel_id, item.reward_id, item.reward_redemption_id, status,
            )
        except Exception as e:
            logger.warning(f"{self.channel_name}: failed to mark a scroll redeem as {status.value} ({e}): {item}")

    async def _refund_scroll(self, item: QueuedScroll):
        if item.reward_id:
            await self._close_redemption(item, TwitchCustomRewardRedemptionStatus.CANCELED)
        if item.credits_spent != 0:
            async with get_async_session() as session:
                await db_utils.add_credits(session, item.user_id, item.credits_spent, "Scroll refund")

        
    # --- [ AUTO RESTART ] ---------------------------------------

    @routine(delta=timedelta(seconds=20), max_attempts=99999)
    async def auto_restart_routine(self):
        if self in self.manager.town_shutdown.held:
            self.last_game_answer = time.time()
            return
        if self.channel_restart_lock.locked():
            async with self.channel_restart_lock:
                self.last_game_answer = time.time()
                return
        game_session: GameSession = await self.get_query("select * from session", essential=True)
        if not game_session and await self.game_not_running():
            # Nothing to wait for, as after a reboot: start it now
            if not self.channel_restart_lock.locked():
                task = self.queue_restart(2, label="Ravenfall isn't running", reason=RestartReason.NOT_RUNNING)
                if task:
                    logger.warning(f"Ravenfall isn't running for {self.channel_name}, starting it")
            return
        if not game_session:
            # Since v0.9.8.3a queries wait for the game's main thread (5 s at
            # most), so a few seconds' hitch fails one: ask again before
            # calling it a crash.
            await asyncio.sleep(5)
            if self.channel_restart_lock.locked():
                return
            game_session = await self.get_query("select * from session", fresh=True, essential=True)
        uptime = None
        if game_session:
            self.last_game_answer = time.time()
            uptime = game_session['secondssincestart']
            if not self.checked_ravenbot:
                # Once after the bot starts: RavenBot may be down while the game is up
                self.checked_ravenbot = True
                await self.start_ravenbot_if_down()
            self.game_version = game_session.get('gameversion') or self.game_version
            self.manager.game_updater.note_version(self, game_session.get('gameversion'))
        if uptime is None:
            # The query server can fail on its own while the game is fine, so
            # only restart once the game hasn't answered for a while.
            silent_for = time.time() - self.last_game_answer
            if silent_for >= GAME_SILENCE_RESTART_SECONDS:
                logger.warning(f"{self.channel_name} hasn't answered a query for {silent_for:.0f} s, restarting")
                self.queue_restart(2, label="Ravenfall hasn't answered for 2 minutes", reason=RestartReason.UNRESPONSIVE)
            else:
                logger.warning(f"{self.channel_name} seems to be offline (session query failed, silent for {silent_for:.0f} s)")
            return

        await self.check_freezes(uptime)
        if not self.auto_restart:
            return
        if not self.restart_period or self.restart_period <= 0:
            return
        if self.restart_task and not self.restart_task.finished():
            return
        period = max(20*60,self.restart_period)
        seconds_to_restart = max(60, period - uptime)
        self.queue_restart(seconds_to_restart, label="Scheduled restart", reason=RestartReason.AUTO, overwrite_same_reason=True)

    # --- [ LONG FREEZES ] ---------------------------------------

    def freeze_restart_pending(self) -> bool:
        """Whether a restart over long loading freezes is counting down or waiting for an event."""
        task = getattr(self, 'restart_task', None)
        return task is not None and task.reason == RestartReason.LONG_FREEZES and not task.finished()

    async def check_freezes(self, uptime: float) -> None:
        """Restarts a game whose loading freezes have grown too long, and ends its
        boss rush while the restart waits (bot/freezewatch.py). `uptime`: seconds
        since the game started."""
        if self.freeze_restart_pending():
            await self.stop_tower_rush()
            return
        threshold = getattr(self, 'freeze_restart_seconds', freezewatch.DEFAULT_THRESHOLD_S)
        town_query = self.__dict__.get('_game_query')
        if threshold <= 0 or uptime < freezewatch.MIN_UPTIME_S or town_query is None:
            return
        freezes = town_query.recent_freezes(freezewatch.FREEZE_WINDOW_S)
        typical = freezewatch.long_freezes(freezes, threshold)
        if typical is None:
            return
        task = self.restart_task
        if task is not None and not task.finished() and not (
            task.reason == RestartReason.AUTO and task.get_time_left() > WARNING_MSG_TIMES[0][0]
        ):
            # It restarts soon anyway, or for a reason of its own (a user, an update)
            return
        task = self.queue_restart(
            WARNING_MSG_TIMES[0][0],  # the whole countdown, with every warning
            label=f"Loading freezes have gotten long ({typical:.0f} s)",
            reason=RestartReason.LONG_FREEZES,
        )
        if task is None:
            return
        last = ", ".join(f"{length:.0f}" for length in freezes[-freezewatch.FREEZE_COUNT:])
        logger.warning(
            f"{self.channel_name}: restarting after {format_seconds(uptime, TimeSize.SMALL, 2, False)} up, "
            f"its typical loading freeze is {typical:.0f} s (the last: {last} s)"
        )
        self.rush_stops = freezewatch.RushStops(freeze_s=typical)
        await self.stop_tower_rush()

    async def stop_tower_rush(self) -> None:
        """Ends the boss rush for the pending restart over long freezes.

        The bot's account says `!tower rush stop` in chat, where everyone sees it.
        As a moderator's, the game ends the rush at once (the fight under way is
        fought out); anyone else's only votes. While the rush runs, it is said
        again a minute later, `RUSH_STOP_TRIES` times at most. While the
        bot isn't in the town's chat it goes to the game as the streamer's.
        """
        if not self.tower_rush_running():
            return
        stops = self.rush_stops
        now = time.monotonic()
        if not stops.due(now):
            if stops.used_up(now):
                logger.error(
                    f"{self.channel_name}: the boss rush still runs after {stops.tries} !tower rush stop, "
                    f"and the restart over long freezes waits for it"
                )
            return
        explain = not stops.explained
        stops.sent(now)  # before awaiting, so the routine and a rush start don't both send one
        logger.info(f"{self.channel_name}: stopping the boss rush for the restart (try {stops.tries})")
        if explain:
            await self.send_chat_message(
                f"Ravenfall's loading freezes have gotten long ({stops.freeze_s:.0f} s), so it restarts soon. "
                f"Ending the boss rush.",
                ignore_error=True,
            )
        await self.run_streamer_command("tower rush stop", "tower_command", "rush stop", ignore_error=True)

    def note_rush_stop_vote(self, message: RavenfallMessage) -> None:
        """A reply that the game took the bot's `!tower rush stop` for a vote: the
        bot isn't a moderator there, so it doesn't send it again."""
        if not self.freeze_restart_pending():
            return
        recipient = message.get('Recipent') or {}
        if not is_bot(recipient.get('Platform') or TWITCH, recipient.get('PlatformId')):
            return
        if not self.rush_stops.refused:
            self.rush_stops.refused = True
            logger.error(
                f"{self.channel_name}: the game took the bot's !tower rush stop for a vote (is the bot a "
                f"moderator there?), and the restart over long freezes waits for the boss rush"
            )

    async def _ravenfall_pre_restart(self):
        if not await self.fetch_all_training():
            logger.warning("Pre-restart: Ravenfall is offline, skipping")
            return
        if self.helper_commands == BOT:
            await self._have_helpers(
                "leave before the restart", self.manager.helper_actions.leave_random(self), wait=HELPER_LEAVE_WAIT,
            )
        else:
            await self.multichat("?randleave")

    async def _restart_ravenfall(
        self,
        run_pre_restart: bool = True,
        run_post_restart: bool = True,
        silent: bool = False,
        *,
        restart_task: RFRestartTask = None,
        before_start: Callable[[], Awaitable[None]] | None = None
    ):
        """Restarts the game, retrying until it comes back up.

        If before_start is given, it runs after the game has stopped, while the
        channel lock is held but the global lock is not, so that several channels
        can sit in it at once.
        """
        self.ravenfall_restart_attempts = 0
        if run_pre_restart:
            await self._ravenfall_pre_restart()

        while True:
            self.ravenfall_restart_attempts += 1
            async with self.channel_restart_lock:
                already_stopped = False
                if before_start:
                    await stop_process(self.sandboxie_box, GAME_PROCESS, close_timeout=GAME_CLOSE_TIMEOUT)
                    already_stopped = True
                    await before_start()
                    before_start = None
                if not silent and self.global_restart_lock.locked():
                    await self.send_chat_message("Waiting for other restarts to finish...", ignore_error=True)
                async with self.global_restart_lock:
                    result = await self._launch_ravenfall(silent, restart_task, already_stopped)
                    if result is True and run_post_restart:
                        await self.channel_post_restart_lock.acquire()

            if result is False:
                return False
            if result is True:
                break

            restart_task = None
            if self.ravenfall_restart_attempts % 3 == 2:
                await self.send_chat_message("Restart failed, retrying in 2 minutes", ignore_error=True)
                await asyncio.sleep(120)
            else:
                await self.send_chat_message("Restart failed, retrying in 20 seconds", ignore_error=True)
                await asyncio.sleep(20)

        if run_post_restart:
            try:
                await self._ravenfall_post_restart()
            except Exception as e:
                logger.error(f"Failed to run post restart for {self.channel_name}: {e}")
            finally:
                self.channel_post_restart_lock.release()
        return True

    async def _launch_ravenfall(self, silent: bool, restart_task: RFRestartTask | None, already_stopped: bool) -> bool | None:
        """Starts the game and waits for it to log in.

        Returns True if it did, None if it timed out and is worth retrying, and
        False if the start command itself failed.
        """
        logger.info(f"Restarting Ravenfall for {self.channel_name}")
        if not silent:
            msg = "Restarting Ravenfall..."
            if restart_task and (not restart_task.sent_reason) and restart_task.label:
                msg += f" Reason: {restart_task.label}"
            await self.send_chat_message(msg, ignore_error=True)
        startup_command = f"cd {get_settings().ravenfall_folder} & {self.ravenfall_start_script}"
        if not already_stopped and await self.game_not_running():
            already_stopped = True  # nothing to stop
        if already_stopped:
            code, text = await start_process(self.sandboxie_box, startup_command)
        else:
            code, text = await restart_process(
                self.sandboxie_box, GAME_PROCESS, startup_command, close_timeout=GAME_CLOSE_TIMEOUT
            )
        if code != 0:
            logger.error(f"Failed to restart Ravenfall for {self.channel_name}: code {code}, text {text}")
            if not silent:
                await self.send_chat_message("Failed to restart Ravenfall!", ignore_error=True)
            return False

        # Answers from the old game say nothing about this one
        if (town_query := self.__dict__.get('_game_query')) is not None:
            town_query.invalidate()
        await asyncio.sleep(5)
        start_time = time.time()
        while time.time() - start_time < self.restart_timeout:
            # The only query sent while the game starts (the restart lock pauses
            # the others), one at a time: a starting game is slow to answer, and
            # a query it gave up on still runs later.
            session: GameSession = await self.get_query(
                "select * from session", suppress_timeout_error=True, fresh=True, essential=True,
            )
            if session and session.get('authenticated', False):
                break
            await asyncio.sleep(LOGIN_POLL_SECONDS)
        else:
            logger.error(f"Failed to authenticate Ravenfall for {self.channel_name}")
            return None

        await self._reconnect_middleman()
        logger.info(f"Restarted Ravenfall for {self.channel_name}")
        await self.start_ravenbot_if_down()
        return True

    async def game_not_running(self) -> bool:
        """Whether the box is known to have no game running. False if its processes couldn't be listed."""
        processes = await list_box_processes(self.sandboxie_box)
        return processes is not None and GAME_PROCESS.lower() not in processes

    async def start_ravenbot_if_down(self) -> None:
        """Starts RavenBot if its box is known not to be running it, as after a reboot."""
        if self.link.hosted:
            return
        # Towns can share a box, and so its RavenBot: one check and start at a time
        async with self.manager.ravenbot_start_lock:
            processes = await list_box_processes(self.sandboxie_box)
            if processes is None or RAVENBOT_PROCESS.lower() in processes:
                return
            logger.warning(f"RavenBot isn't running for {self.channel_name}, starting it")
            try:
                code, text = await self.start_ravenbot()
            except Exception as e:
                logger.error(f"Failed to start RavenBot for {self.channel_name}: {e}", exc_info=True)
                return
            if code != 0:
                logger.error(f"Failed to start RavenBot for {self.channel_name}: code {code}, text {text}")

    async def _reconnect_middleman(self, attempts: int = 3, retry_delay: float = 5):
        """Points the middleman at the new game process after a restart.

        Middleman builds before the read-error fix keep their socket to the old
        game and drop the next message written into it (a viewer's !join), so
        this reconnects whether or not the middleman runs with timeouts.
        """
        if not self.manager.middleman_connected or self.link.hosted:
            return  # a hosted town's game connects to the middleman by itself
        timeout = 60 if self.manager.middleman_power_saving else 0
        for attempt in range(1, attempts + 1):
            response = await self.link.reconnect(timeout)
            if response.get('success'):
                logger.info(f"Reconnected the middleman to Ravenfall for {self.channel_name}")
                return
            logger.warning(
                f"Failed to reconnect the middleman to Ravenfall for {self.channel_name} "
                f"(attempt {attempt}/{attempts}): {response.get('error')}"
            )
            if attempt < attempts:
                await asyncio.sleep(retry_delay)
        logger.error(f"Gave up reconnecting the middleman to Ravenfall for {self.channel_name}")

    async def _stop_ravenfall(self):
        async with self.channel_restart_lock:
            logger.info(f"Shutting down Ravenfall for {self.channel_name}")
            await self.send_chat_message("Shutting down Ravenfall...", ignore_error=True)
            await stop_process(self.sandboxie_box, GAME_PROCESS, close_timeout=GAME_CLOSE_TIMEOUT)

    async def _ravenfall_post_restart(self):
        # Wait for the game to start rejoining players
        start_time = time.time()
        while True:
            if time.time() - start_time > self.restart_timeout:
                logger.warning(f"Timed out waiting for players to join after restart in {self.channel_name}")
                await self.send_chat_message(
                    f"Players did not join back @{get_settings().owner_twitch_username}", ignore_error=True
                )
                return
                
            await asyncio.sleep(1)
            session: GameSession = await self.get_query(
                "select * from session", suppress_timeout_error=True, fresh=True, essential=True,
            )
            if session and session['players'] > 0:
                break

        # Wait for the game to finish rejoining players
        player_count = 0
        deadline = time.time() + self.restart_timeout
        while time.time() < deadline:
            await asyncio.sleep(2)
            session: GameSession = await self.get_query(
                "select * from session", suppress_timeout_error=True, fresh=True, essential=True,
            )
            if not session:
                continue
            new_player_count = session['players']
            if player_count > 0 and new_player_count == player_count:
                break
            player_count = new_player_count
        else:
            logger.warning(f"Timed out waiting for players to finish joining in {self.channel_name}")

        if self.helper_commands == BOT:
            # `restore_leavers` keeps out of the town until channel_post_restart_lock is released
            await self._have_helpers(
                "come back after the restart", self.manager.helper_actions.undo_leaves(self), wait=HELPERS_BACK_WAIT,
            )
        else:
            await self.multichat("?undorandleave")
        # if not self.manager.middleman_connected:
        #     r = await send_multichat_command(
        #         text="?sailall",
        #         user_id=self.channel_id,
        #         user_name=self.channel_name,
        #         channel_id=self.channel_id,
        #         channel_name=self.channel_name
        #     )
        #     if r['status'] != 200:
        #         await self.send_chat_message("?sailall")
        # else:
            # await self.restore_sailors()
            # await self.restore_auto_raids()
        if self.manager.middleman_connected and self.auto_restore_raids:
            await self.restore_auto_raids()

    @property
    def _ravenbot_start_command(self) -> str:
        return f"cd {get_settings().ravenbot_folder} & start RavenBot.exe"

    # The hosted RavenBot isn't ours to stop or start: its towns have no RavenBot.exe

    async def stop_ravenbot(self):
        if self.link.hosted:
            return
        await stop_process(self.sandboxie_box, "RavenBot.exe")

    async def start_ravenbot(self):
        if self.link.hosted:
            return 0, ""
        return await start_process(self.sandboxie_box, self._ravenbot_start_command)

    async def restart_ravenbot(self):
        if self.link.hosted:
            return
        await restart_process(self.sandboxie_box, "RavenBot.exe", self._ravenbot_start_command)

    async def _monitor_ravenbot_response_task(self, command: str, timeout: float = 5, resend_text: str = None):
        """
        Monitor for RavenBot's response to a command.
        If no response, restart RavenBot up to MAX_RETRIES times.
        If still unresponsive after MAX_RETRIES, restart Ravenfall.
        """
        if self.link.hosted:
            return  # auto_restart_routine watches the game; the bot can't do anything about RavenBot
        if self.monitoring_paused or self.is_monitoring or self.manager.game_updater.holding_restarts or self in self.manager.town_shutdown.held:
            return
        if self._restart_in_progress():
            return

        self.is_monitoring = True
        self.current_monitor = {
            'command': command,
            'start_time': time.time()
        }
        try:
            asked_to_retry = await self._await_ravenbot_response(command, timeout, resend_text)
        finally:
            self.is_monitoring = False
            self.current_monitor = None
        if asked_to_retry and resend_text:
            self.monitor_ravenbot_response(command, timeout, resend_text)

    def _restart_in_progress(self) -> bool:
        return self.is_restarting() or self.channel_post_restart_lock.locked()

    async def _await_ravenbot_response(self, command: str, timeout: float, resend_text: str | None) -> bool:
        """Waits for RavenBot to respond, and restarts things if it doesn't.

        Returns True if the command should be tried again.
        """
        logger.debug(f"Monitoring for response to command: {command} in {self.channel_name}")
        
        while self.sub_event == RFChannelSubEvent.DUNGEON_PREPARE:
            await asyncio.sleep(5)

        # Wait for any message from RavenBot
        watches_chat = not self.manager.middleman_connected
        if watches_chat:
            if not self.can_chat_on(TWITCH):
                return False  # no way to see whether it responds
            response = await self.twitch_message_waiter.wait_for_message(
                check=lambda m: m.is_ravenbot,
                timeout=timeout,
                max_age=1  
            )
        else:
            response = await self.ravenbot_waiter.wait_for_message(
                timeout=timeout,
                max_age=1,
                check=lambda m: True
            )
        
        asked_to_retry = False
        if response is None:
            # The game going down is why it didn't respond, so don't count this as a failure
            if self._restart_in_progress():
                return False
            if watches_chat and not self.can_chat_on(TWITCH):
                return False  # chat went away, not RavenBot

            # No response, handle retry or restart
            current_time = time.time()
            
            # Reset counter if last attempt was long ago
            if current_time - self.ravenbot_restart_attempts['last_attempt'] > RETRY_WINDOW:
                self.ravenbot_restart_attempts['count'] = 0
            
            self.ravenbot_restart_attempts['count'] += 1
            self.ravenbot_restart_attempts['last_attempt'] = current_time
            attempts = self.ravenbot_restart_attempts['count']
            attempts_remaining = MAX_RETRIES - attempts
            
            resp_retry = "Hmm , let me restart RavenBot..."
            resp_retry_2 = "Hmm , let me restart RavenBot again.."
            resp_user_retry = "Okay , try again"
            resp_user_retry_2 = "Okay , try again, surely this time it will work"
            resp_restart_ravenfall = "okie then i will restart Ravenfall, please hold..."
            resp_giveup = f"I give up, please try again later (pinging @{get_settings().owner_twitch_username})"

            if resend_text:
                resp_retry = "Hmm"
                resp_retry_2 = "Hmm ..."
                resp_user_retry = resend_text
                resp_user_retry_2 = resend_text
                resp_restart_ravenfall = "Hmm ........."
                resp_giveup = f"I give up @{get_settings().owner_twitch_username} dinkDonk"
            
            if attempts_remaining > 0:
                if attempts == 1:
                    await self.send_chat_message(resp_retry)
                elif attempts > 1 and attempts < MAX_RETRIES:
                    await self.send_chat_message(resp_retry_2)

                await self.restart_ravenbot()
                await asyncio.sleep(3)
                asked_to_retry = True
                
                await self.send_chat_message(resp_user_retry)
            elif attempts_remaining == 0 and self.manager.game_updater.blocks_restart(RestartReason.UNRESPONSIVE):
                # Restarting would leave the town stuck on the game's update screen
                await self.send_chat_message(resp_giveup)
            elif attempts_remaining == 0:
                await self.send_chat_message(resp_restart_ravenfall)
                restart_task = self.queue_restart(
                    time_to_restart=10,  # Start restart in 10 seconds
                    label="Ravenfall is not responding",
                    reason=RestartReason.UNRESPONSIVE
                )
                if restart_task:
                    await restart_task.wait()
                await self.send_chat_message(resp_user_retry_2)
                asked_to_retry = True
            else:
                await self.send_chat_message(resp_giveup)
        else:
            logger.debug(f"Received a response to command: {command} in {self.channel_name}")

        return asked_to_retry

    def monitor_ravenbot_response(self, command: str, timeout: float = 10.0, resend_text: str = None):
        asyncio.create_task(self._monitor_ravenbot_response_task(command, timeout, resend_text))

    def queue_restart(self, time_to_restart: int | None = None, mute_countdown: bool = False, label: str = "", reason: RestartReason | None = None, overwrite_same_reason: bool = False, force: bool = False, before_start: Callable[[], Awaitable[None]] | None = None):
        if self.manager.game_updater.holding_restarts and reason != RestartReason.GAME_UPDATE:
            logger.info(f"Not queuing restart for {self.channel_name} because a game update is in progress.")
            return
        if self.manager.game_updater.blocks_restart(reason, force):
            logger.debug(f"Not queuing restart for {self.channel_name} because a game update is available.")
            return
        if self in self.manager.town_shutdown.held and reason != RestartReason.SHUTDOWN:
            logger.info(f"Not queuing restart for {self.channel_name} because the town is shut down.")
            return
        if self.monitoring_paused and reason not in (RestartReason.USER, RestartReason.GAME_UPDATE, RestartReason.SHUTDOWN):
            logger.error(f"Not queuing restart for {self.channel_name} because monitoring is paused.", exc_info=True)
            return
        allow_overwrite = True
        if self.restart_task:
            if self.restart_task.reason == reason:
                allow_overwrite = overwrite_same_reason
            if self.restart_task.finished():
                allow_overwrite = True
        if not allow_overwrite:
            return
        if self.restart_task:
            self.restart_task.cancel()
        self.restart_task = RFRestartTask(self, self.manager, time_to_restart, mute_countdown, label, reason, force, before_start)
        self.restart_task.start()
        logger.info(f"Restart task queued for {self.channel_name} with label {label} in {format_seconds(time_to_restart, TimeSize.SMALL, 2, False)}.")
        return self.restart_task

    def postpone_restart(self, seconds: int):
        if self.restart_task:
            self.restart_task.postpone(seconds)
    
    def cancel_restart(self):
        if self.restart_task is None:
            return False
        self.restart_task.cancel()  # _restart_ravenfall releases its locks as it unwinds
        return True
    
    # --- [ AUTO RAID ] ---------------------------------------

    async def game_event_fetch_auto_raids(self, old_sub_event: RFChannelSubEvent, sub_event: RFChannelSubEvent):
        if old_sub_event != sub_event and sub_event == RFChannelSubEvent.RAID:
            await asyncio.sleep(2)
            await self.fetch_auto_raids()

    async def process_auto_raid_sessionless(self, message: RavenfallMessage, key: str):
        async with get_async_session() as session:
            await self.process_auto_raid(session, message, key)
    
    async def process_auto_raid(self, session: AsyncSession, message: RavenfallMessage, key: str):
        char_id = message['Recipent']['CharacterId']
        twitch_name = message['Recipent']['PlatformUserName']
        twitch_id = message['Recipent']['PlatformId']
        match key:
            case "auto_raid_activate_count":
                await self.add_auto_raid(session, char_id, twitch_id, twitch_name, int(message['Args'][0]))
            case "auto_raid_activate":
                await self.add_auto_raid(session, char_id, twitch_id, twitch_name)
            case "auto_raid_activate_cost":
                await self.add_auto_raid(session, char_id, twitch_id, twitch_name)
            case "auto_raid_deactivate":
                await self.remove_auto_raid(session, char_id)
            case "auto_raid_status_none":
                await self.remove_auto_raid(session, char_id)
            case "join_welcome":
                if self.auto_restore_raids:
                    await self.restore_auto_raid(session, char_id, twitch_name)
    
    async def add_auto_raid(self, session: AsyncSession, char_id: str, twitch_id: str, username: str, count: int = 2147483647):
        _char = await db_utils.get_character(session, char_id, twitch_id=twitch_id, name=username)
        result = await session.execute(
            select(AutoRaidStatus).where(AutoRaidStatus.char_id == char_id)
        )
        auto_raid_obj = result.scalar_one_or_none()
        if auto_raid_obj is None:
            auto_raid_obj = AutoRaidStatus(
                char_id=char_id,
                auto_raid_count=count
            )
            session.add(auto_raid_obj)
        else:
            auto_raid_obj.auto_raid_count = count
        logging.debug(f"Added auto raid for {username} with count {count}")
    
    async def remove_auto_raid(self, session: AsyncSession, char_id: str):
        result = await session.execute(
            select(AutoRaidStatus).where(AutoRaidStatus.char_id == char_id)
        )
        auto_raid_obj = result.scalar_one_or_none()
        if auto_raid_obj is not None:
            await session.delete(auto_raid_obj)
        logging.debug(f"Removed auto raid for {char_id}")

    async def get_auto_raids(self, session: AsyncSession, char_ids: list[str]):
        result = await session.execute(
            select(AutoRaidStatus).where(AutoRaidStatus.char_id.in_(char_ids))
        )
        return result.scalars().all()

    async def fetch_auto_raids(self):
        if not self.manager.middleman_connected:
            return
        chars = await self.get_players()
        if chars is None:
            logger.warning(f"{self.channel_name}: could not get players, skipping fetch_auto_raids")
            return
        char_id_to_player = {char['id']: char for char in chars}

        # Ask the game with no database session open. A session that has
        # written holds SQLite's write lock until it commits, and one round
        # trip per auto raider can take longer than other writers wait.
        async with get_async_session() as session:
            result = await session.execute(
                select(AutoRaidStatus)
                .where(
                    AutoRaidStatus.char_id.in_(char_id_to_player.keys()),
                    AutoRaidStatus.auto_raid_count != 2147483647
                )
            )
            senders = []
            for auto_raid in result.scalars().all():
                char_data = char_id_to_player.get(auto_raid.char_id)
                if not char_data:
                    continue
                sender = await self.build_sender_from_character_id(
                    char_id=auto_raid.char_id,
                    session=session,
                    default_username=char_data['name']
                )
                if sender:
                    senders.append(sender)

        updates = []
        for sender in senders:
            msg = RavenBotTemplates.auto_raid_status(sender)
            response = await self.link.send_to_game_and_wait(msg)
            if response['success'] and response['responses']:
                match = self.rfloc.identify_string(response['responses'][0]['Format'])
                if match is None:
                    logger.warning(
                        f"{self.channel_name}: unrecognized auto raid status response: "
                        f"{response['responses'][0]['Format']!r}"
                    )
                    continue
                updates.append((response['responses'][0], match.key))

        if not updates:
            return
        async with get_async_session() as session:
            for message, key in updates:
                await self.process_auto_raid(session, message, key)
    
    async def restore_auto_raids(self):
        if not self.manager.middleman_connected:
            return
            
        chars = await self.get_players()
        if chars is None:
            logger.warning(f"{self.channel_name}: could not get players, skipping restore_auto_raids")
            return
        char_id_to_player = {char['id']: char for char in chars}
        logging.debug(f"Restoring auto raids for {len(char_id_to_player)} characters")
        
        async with get_async_session() as session:
            result = await session.execute(
                select(AutoRaidStatus)
                .where(AutoRaidStatus.char_id.in_(char_id_to_player.keys()))
            )
            msgs = []
            for auto_raid in result.scalars().all():
                char_data = char_id_to_player.get(auto_raid.char_id)
                if not char_data:
                    continue
                sender = await self.build_sender_from_character_id(
                    char_id=auto_raid.char_id,
                    session=session,
                    default_username=char_data['name']
                )
                if sender:
                    msgs.append(RavenBotTemplates.auto_join_raid(sender, auto_raid.auto_raid_count))

        for msg in msgs:
            await self.link.send_to_game_and_wait(msg)
    
    async def restore_auto_raid(self, session: AsyncSession, char_id: str, username: str):
        if not self.manager.middleman_connected:
            return
                    
        result = await session.execute(
            select(AutoRaidStatus)
            .where(AutoRaidStatus.char_id == char_id)
        )
        auto_raid = result.scalar_one_or_none()
        
        if auto_raid is not None:
            sender = await self.build_sender_from_character_id(char_id, session=session, default_username=username)
            if not sender:
                logging.debug(f"Could not build sender for character {char_id}")
                return
                
            logging.debug(f"Restoring auto raid for {sender.get('display_name', username)}")
            msg = RavenBotTemplates.auto_join_raid(sender, auto_raid.auto_raid_count)
            await self.link.send_to_game_and_wait(msg)
        else:
            logging.debug(f"No auto raid found for {username}")   

    async def restore_sailors(self):
        if not self.manager.middleman_connected:
            return
        chars = await self.get_players()
        if chars is None:
            logger.warning(f"{self.channel_name}: could not get players, skipping restore_sailors")
            return
        char_id_to_player = {char['id']: char for char in chars}

        logging.debug(f"Restoring sailors for {len(chars)} characters")
        async with get_async_session() as session:
            result = await session.execute(
                select(Character)
                .where(Character.id.in_(char_id_to_player.keys()))
            )
            characters = result.scalars().all()

            for char in characters:
                char_data = char_id_to_player.get(char.id)
                if not char_data:
                    continue
                if char_data['training'] != "None":
                    continue
                if char.training != "Sailing":
                    continue
                sender = await self.build_sender_from_character_id(char.id, session=session, default_username=char_data['name'])
                if not sender:
                    logging.debug(f"Could not build sender for character {char.id}")
                    return
                msg = RavenBotTemplates.sail(sender)
                await self.link.send_to_game_and_wait(msg)
    
    async def restore_sailor(self, username: str):
        if not self.manager.middleman_connected:
            return
        char = await self.get_player(username)
        if not char:
            return
        if char['training'] != "None":
            return
        async with get_async_session() as session:
            result = await session.execute(
                select(Character.training)
                .where(Character.id == char['id'])
            )
            training = result.scalar_one_or_none()
            if not training:
                return
            if training != "Sailing":
                return
            sender = await self.build_sender_from_character_id(char['id'], session=session)
            if not sender:
                logging.debug(f"Could not build sender for character {char['id']}")
                return
            msg = RavenBotTemplates.sail(sender)
            logging.debug(f"Restoring sailing for {username}")
            await self.link.send_to_game_and_wait(msg)

    async def fetch_all_training(self) -> bool:
        """Records what each player is training. Returns False if the game gave no player list."""
        if not self.manager.middleman_connected:
            return True
        chars = await self.get_players()
        if chars is None:
            return False
        char_id_to_player = {char['id']: char for char in chars}
        
        async with get_async_session() as session:
            result = await session.execute(
                select(Character)
                .where(
                    Character.id.in_(char_id_to_player.keys()),
                )
            )
            characters = result.scalars().all()
            for char in characters:
                char_data = char_id_to_player.get(char.id)
                if not char_data:
                    continue
                training = char_data['training']
                if (not training) or training == "None":
                    # No island and no ferry is a dungeon or the tower, not sailing.
                    if char_data['sailing']:
                        training = "Sailing"
                    else:
                        continue
                char.training = training
        return True
    
    async def fetch_training(self, username: str, wait_first: bool = False, game_reply: bool = False):
        """Records what a player trains. `game_reply`: the game has already done what the message says.

        Otherwise the message is on its way to the game, so the player list has to
        be read after `wait_first`'s second. A burst of game replies (players
        rejoining after a restart) shares one player list.
        """
        if not self.manager.middleman_connected:
            return
        since = time.monotonic()
        if wait_first:
            await asyncio.sleep(1)
            if not game_reply:
                since = time.monotonic()
        char = await self.get_player(username, newer_than=since)
        if not char:
            return
        async with get_async_session() as session:
            result = await session.execute(
                select(Character)
                .where(Character.id == char['id'])
            )
            char_db = result.scalar_one_or_none()
            if not char_db:
                return
            training = char['training']
            if (not training) or training == "None":
                # No island and no ferry is a dungeon or the tower, not sailing.
                if char['sailing']:
                    training = "Sailing"
                else:
                    return
            char_db.training = training