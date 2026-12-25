from __future__ import annotations
from typing import TYPE_CHECKING, Dict
from dataclasses import dataclass, field
from datetime import datetime

from .bans import CommandBans

if TYPE_CHECKING:
    from twitchAPI.chat import Chat
    from twitchAPI.twitch import Twitch
    
    from bot.kick.connection import KickConnection
    from bot.kick.rewards import KickRewards
    from bot.ravenfallmanager import RFChannelManager
    from ravenpy import RavenNest

@dataclass
class GlobalContext:
    # Set by bot/twitchconnection.py, and None whenever Twitch is off or not connected
    twitch_chat: Chat | None = None
    bot_twitch: Twitch | None = None
    channel_twitches: Dict[str, Twitch] = field(default_factory=dict)  # channel id -> Twitch
    # Set by main.py. It does nothing unless KICK_ENABLED
    kick: KickConnection | None = None
    kick_rewards: KickRewards | None = None
    
    ravennest: RavenNest = None
    ravenfall_manager: RFChannelManager = None
    # Who may not use which commands. Empty until `load()`.
    command_bans: CommandBans = field(default_factory=CommandBans)
    # When this process started, for `uptime`. Set when the context is made.
    started_at: datetime = field(default_factory=datetime.now)
