from __future__ import annotations
from typing import TYPE_CHECKING, Dict, List
from dataclasses import dataclass, field
from datetime import datetime

from .bans import CommandBans

if TYPE_CHECKING:
    from twitchAPI.chat import Chat
    from twitchAPI.twitch import Twitch
    from twitchAPI.eventsub.websocket import EventSubWebsocket
    
    from bot.ravenfallmanager import RFChannelManager
    from ravenpy import RavenNest

@dataclass
class GlobalContext:
    twitch_chat: Chat = None
    bot_twitch: Twitch = None
    channel_twitches: Dict[str, Twitch] = field(default_factory=dict)  # channel id -> Twitch
    _twitch_channel_eventsubs: List[EventSubWebsocket] = field(default_factory=list)
    
    ravennest: RavenNest = None
    ravenfall_manager: RFChannelManager = None
    # Who may not use which commands. Empty until `load()`.
    command_bans: CommandBans = field(default_factory=CommandBans)
    # When this process started, for `uptime`. Set when the context is made.
    started_at: datetime = field(default_factory=datetime.now)
