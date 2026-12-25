from typing import List, Dict
from .clients.session import get_session
from .config import REGISTRY, ChannelConfig, ConfigError, get_settings
from .ravenfallchannel import RFChannel
from .models import GameMultiplier, RFMiddlemanMessage, RFChannelEvent, Village
from . import middleman
from .townlink import CONNECTION_IDENTIFIERS, Origin
from .messageprocessor import MessageProcessor, RavenMessage, MessageMetadata, ClientInfo
from twitchAPI.chat import Chat, ChatMessage, Twitch
from ravenpy import RavenNest, ExpMult
import asyncio
import aiohttp
import logging
from utils.routines import routine
from utils.websocket_client import AutoReconnectingWebSocket
from datetime import timedelta, datetime, timezone
from .ravenfallrestarttask import RestartReason
from .ravenfallupdater import RFGameUpdater, fetch_latest_release
from .ravenfallshutdown import RFTownShutdown
from .playerfeed import PlayerFeed
from .stockfeed import StockFeed
from .helpers.actions import HelperActions
from .helpers.compare import MultichatComparison
from .helpers.refresh import HelperRefresher
from .helpers.registry import HelperRegistry
from .helpers.source import HelperSource, MultichatSource, RegistrySource
from .identity import Identities
from .kick.connection import KickConnection
from .kick.messages import IncomingMessage
from .prometheus import get_prometheus_instant
from utils.alert_monitor import BatchAlertMonitor
from utils.runshell import runshell
from async_lru import alru_cache

logger = logging.getLogger(__name__)

RAVENNEST_TIMEOUT = aiohttp.ClientTimeout(total=5)

class RFChannelManager:
    def __init__(self, config: List[ChannelConfig], chat: Chat | None, rfapi: RavenNest, twitches: dict[str, Twitch]):
        self.config = config
        self.rfapi = rfapi
        # Both come and go with the Twitch connection (bot/twitchconnection.py)
        self.chat = chat
        self.twitches = twitches
        # The bot's Kick connection. Set by main.py; `can_chat` says whether it works
        self.kick: KickConnection | None = None
        # Who Kick users are, and whose characters play in Kick towns
        self.identities = Identities(rfapi)
        self.channels: List[RFChannel] = []
        self.channel_id_to_channel: Dict[str, RFChannel] = {}
        self.channel_name_to_channel: Dict[str, RFChannel] = {}
        self.ravennest_is_online = True
        self.global_multiplier = 1.0
        self.global_multiplier_last_change = datetime.now(timezone.utc)

        self.rf_message_processor: MessageProcessor | None = None
        self.global_restart_lock = asyncio.Lock()
        self.ravenbot_start_lock = asyncio.Lock()  # RFChannel.start_ravenbot_if_down, for towns sharing a box
        self.middleman_enabled = False
        self.middleman_power_saving = False
        self.middleman_connected = False
        self.middleman_processor_server_client_count = 0
        self.game_updater = RFGameUpdater(self)
        self.town_shutdown = RFTownShutdown(self)
        self.started = False
        self.load_channels()

        self.global_resync_lock = asyncio.Lock()
        self.item_alert_monitor: ItemAlertMonitor = None
        self.ram_usage_alert_monitor: RAMUsageAlertMonitor = None
        self.player_feed = PlayerFeed(self)
        self.stock_feed = StockFeed(self)
        # The helper accounts' characters; None unless HELPER_REGISTRY_ENABLED is on
        self.helpers: HelperRegistry | None = None
        self.helper_refresher: HelperRefresher | None = None
        # What the helpers do in the game, in the towns whose `helper_commands` is "bot"
        self.helper_actions: HelperActions | None = None
        self.helper_comparison: MultichatComparison | None = None
        settings = get_settings()
        if settings.helper_registry_enabled:
            self.helpers = HelperRegistry()
            self.helper_refresher = HelperRefresher(self, self.helpers)
            self.helper_actions = HelperActions(self)
            if settings.has_multichat:
                self.helper_comparison = MultichatComparison(self.helpers, self._town_names)
        # Where everything that needs the helpers' characters or stock asks for them
        self.helper_source: HelperSource
        if settings.helper_reads == REGISTRY:
            if self.helpers is None:
                raise ConfigError("HELPER_READS=registry needs HELPER_REGISTRY_ENABLED=1")
            self.helper_source = RegistrySource(self.helpers, self._town_names)
        else:
            self.helper_source = MultichatSource(self.helpers)

    def _town_names(self) -> Dict[str, str]:
        return {c.channel_id: c.channel_name for c in self.channels}

    async def list_box_pids(self) -> Dict[str, List[str]]:
        """The process ids running in each town's Sandboxie box, by channel name."""
        start_path = get_settings().sandboxie_start_path
        responses = await asyncio.gather(*(
            runshell(f"\"{start_path}\" /box:{channel.sandboxie_box} /silent /listpids")
            for channel in self.channels
        ))
        return {
            channel.channel_name: (output or "").splitlines()
            for channel, (_code, output) in zip(self.channels, responses)
        }

    def load_channels(self):
        for channel in self.config:
            self.channels.append(RFChannel(channel, self))
        for channel in self.channels:
            self.channel_id_to_channel[channel.channel_id] = channel
            self.channel_name_to_channel[channel.channel_name] = channel    
        
    async def start(self):
        await self.identities.start()
        for channel in self.channels:
            await channel.start()
        self.mult_check_routine.start()
        self.resync_routine.start()
        self.update_boosts_routine.start()
        self.latest_version_routine.start()
        settings = get_settings()
        msg_processor_host = settings.rf_middleman_processor_host
        msg_processor_port = settings.rf_middleman_processor_port
        if msg_processor_host and msg_processor_port:
            self.rf_message_processor = MessageProcessor(
                host=msg_processor_host,
                port=msg_processor_port,
            )
            self.rf_message_processor.start()
            self.rf_message_processor.add_message_callback(self.handle_processor_message)
            self.rf_message_processor.add_connection_callback(self.on_processor_connect)
            self.rf_message_processor.add_disconnection_callback(self.on_processor_disconnect)
        else:
            logger.info("RF_MIDDLEMAN_PROCESSOR_HOST or RF_MIDDLEMAN_PROCESSOR_PORT not set, not starting message processor")
        self.item_alert_monitor = ItemAlertMonitor(self)
        self.ram_usage_alert_monitor = RAMUsageAlertMonitor(self)
        await self.item_alert_monitor.start()
        await self.ram_usage_alert_monitor.start()
        self.player_feed.start()
        self.stock_feed.start()
        if self.helper_refresher is not None:
            self.helper_refresher.start()
        if self.helper_actions is not None:
            self.restore_leavers_routine.start()
        if self.helper_comparison is not None:
            self.helper_comparison.start()
        self.started = True

    async def stop(self):
        self.started = False
        await self.identities.stop()
        for channel in self.channels:
            await channel.stop()
        self.mult_check_routine.cancel()
        self.resync_routine.cancel()
        self.latest_version_routine.cancel()
        self.restore_leavers_routine.cancel()
        if self.rf_message_processor:
            await self.rf_message_processor.astop()
        await self.item_alert_monitor.stop()
        await self.ram_usage_alert_monitor.stop()
        await self.player_feed.stop()
        await self.stock_feed.stop()
        if self.helper_comparison is not None:
            await self.helper_comparison.stop()
        if self.helper_refresher is not None:
            await self.helper_refresher.stop()

    async def event_twitch_message(self, message: ChatMessage):
        if not self.started:
            return
        for channel in self.channels:
            if channel.channel_id == message.room.room_id:
                await channel.event_twitch_message(message)

    async def event_kick_message(self, message: IncomingMessage):
        if not self.started:
            return
        if channel := self.channel_id_to_channel.get(message.channel_id):
            await channel.event_kick_message(message)

    async def handle_processor_message(self, message: RavenMessage, metadata: MessageMetadata, client_info: ClientInfo):
        out_message = message.copy()
        for channel in self.channels:
            if metadata.connection_id == channel.middleman_connection_id:
                origin = channel.link.origin(metadata.source)
                if origin is None:
                    logger.error(f"Unknown source: {metadata.source}")
                if not metadata.is_api:
                    if origin is Origin.RAVENBOT:
                        asyncio.create_task(channel.event_ravenbot_message(message))
                    elif origin is Origin.GAME:
                        asyncio.create_task(channel.event_ravenfall_message(message))
                if message.get('Identifier') in CONNECTION_IDENTIFIERS:
                    break  # on to the other end as it is
                if origin is Origin.RAVENBOT:
                    out_message = await channel.process_ravenbot_message(message.copy(), metadata)
                elif origin is Origin.GAME:
                    out_message = await channel.process_ravenfall_message(message.copy(), metadata)
                if (
                    origin in (Origin.GAME, Origin.API_TO_RAVENBOT)
                    and isinstance(out_message, dict)
                    and out_message.get('block') is not True
                ):
                    try:
                        channel.expect_ravenbot_chat(out_message)
                    except Exception:
                        logger.warning("Failed to track a message for RavenBot", exc_info=True)
                break
        else:
            logger.error(f"Unknown connection id: {metadata.connection_id}")
        if out_message is None or out_message.get('block') is True:
            return {"block": True}
        return {"message": out_message}

    async def on_processor_connect(self, client_info: ClientInfo):
        self.middleman_connected = True
        self.middleman_enabled = True
        self.middleman_processor_server_client_count += 1
        serverconf, err = await middleman.get_config()
        if not err:
            self.middleman_power_saving = not serverconf['disableTimeout']

    async def on_processor_disconnect(self, client_info: ClientInfo):
        self.middleman_processor_server_client_count -= 1
        if self.middleman_processor_server_client_count <= 0:
            self.middleman_enabled = False
            self.middleman_connected = False

    def get_channel(self, *, channel_id: str | None = None, channel_name: str | None = None) -> RFChannel | None:
        if channel_id:
            if channel_id in self.channel_id_to_channel:
                return self.channel_id_to_channel[channel_id]
        elif channel_name:
            if channel_name in self.channel_name_to_channel:
                return self.channel_name_to_channel[channel_name]
        return None

    @routine(delta=timedelta(seconds=45), max_attempts=99999)
    async def mult_check_routine(self):
        now = datetime.now(timezone.utc)
        old_online = self.ravennest_is_online
        is_online = False
        multiplier: ExpMult | None = None
        attempts = 3
        while attempts > 0:
            try:
                async with get_session().get(f"https://www.ravenfall.stream/api/game/exp-multiplier", ssl=False, timeout=RAVENNEST_TIMEOUT) as response:
                    data: GameMultiplier = await response.json()
                    if data:
                        is_online = True
                        if data["multiplier"] != self.global_multiplier:
                            self.global_multiplier = data["multiplier"]
                            self.global_multiplier_last_change = now
                        multiplier = ExpMult(**data)
                    break
            except Exception as e:
                logger.error(f"Can't connect to Ravenfall API: {e}")
            attempts -= 1
        self.ravennest_is_online = is_online
        
        if self.ravennest_is_online != old_online:
            if self.ravennest_is_online:
                msg = "🟢 RavenNest is online!"
            else:
                msg = "🔴 RavenNest is offline!"
            for channel in self.channels:
                await channel.send_chat_message(msg)

        if not self.ravennest_is_online:
            return
        if multiplier.multiplier <= 1:
            return
        if (now - self.global_multiplier_last_change) < timedelta(minutes=1, seconds=30):
            return
        for channel in self.channels:
            if channel.channel_restart_lock.locked():
                continue
            if channel.monitoring_paused:
                continue
            if channel.multiplier['multiplier'] != self.global_multiplier:
                logger.debug(f"Multiplier mismatch for {channel.channel_name}: {channel.multiplier['multiplier']} != {self.global_multiplier}")
                if channel.restart_task and channel.restart_task.get_time_left() > 120:
                    channel.queue_restart(90, label="Town is desynced; multiplier is not updating", reason=RestartReason.MULTIPLIER_DESYNC)
                await channel.ask_multiplier()
    
    @alru_cache(ttl=10)
    async def check_update_endpoint(self):
        try:
            release = await fetch_latest_release()
            self.game_updater.note_latest_version(release.version)
            return True
        except Exception:
            return False

    @routine(delta=timedelta(minutes=5), max_attempts=99999)
    async def latest_version_routine(self):
        await self.game_updater.refresh_latest_version()

    async def get_desync_info(self) -> Dict[str, float]:
        """The desync in seconds of each of the bot's towns that has a recent one, by channel name."""
        return self._by_name(await self.helper_source.town_desyncs())

    async def get_total_item_count(self) -> Dict[str, float]:
        """How many items the helpers in each of the bot's towns have, by channel name."""
        return self._by_name(await self.helper_source.item_counts())

    def _by_name(self, by_id: Dict[str, float]) -> Dict[str, float]:
        return {c.channel_name: by_id[i] for i, c in self.channel_id_to_channel.items() if i in by_id}

    @routine(delta=timedelta(seconds=60), max_attempts=99999)
    async def resync_routine(self):
        data = await self.get_desync_info()
        
        async def resync_task(channel: RFChannel):
            async with self.global_resync_lock:
                await channel.relog_helper()
                await asyncio.sleep(60)
                
        tasks = []                
        for channel_name, desync in data.items():
            if not self.ravennest_is_online:
                continue
            if abs(desync) < 30:  # 30 seconds
                continue
            channel = self.channel_name_to_channel[channel_name]
            if channel.monitoring_paused:
                continue
            if channel.event == RFChannelEvent.DUNGEON:
                continue
            if channel.channel_restart_lock.locked():
                continue
            if channel.channel_post_restart_lock.locked():
                continue
            tasks.append(resync_task(channel))
        if tasks:
            await asyncio.gather(*tasks)
    
    @routine(delta=timedelta(minutes=1), max_attempts=99999)
    async def restore_leavers_routine(self):
        """Puts back helpers the bot took out of a town, when what took them out didn't."""
        try:
            await self.helper_actions.restore_leavers()
        except Exception:
            logger.error("Couldn't put helpers back", exc_info=True)

    @routine(delta=timedelta(hours=3), wait_first=True, max_attempts=99999)
    async def update_boosts_routine(self):
        for channel in self.channels:
            if channel.channel_restart_lock.locked():
                async with channel.channel_restart_lock:
                    return
            while True:
                if not await channel.update_boost():
                    await asyncio.sleep(30)
                else:
                    break
            await asyncio.sleep(120)

class ItemAlertMonitor(BatchAlertMonitor):
    def __init__(self, rfmanager: RFChannelManager):
        super().__init__(interval=30, timeout=3*60, alert_interval=60*60, name='ItemAlertMonitor')
        self.rfmanager = rfmanager
        self.last_counts = {}
        
    async def check_condition(self):
        items = await self.rfmanager.get_total_item_count()
        alerts = {}
        for channel_name, item_count in items.items():
            last_count = self.last_counts.get(channel_name, item_count-1)
            logger.debug(f"[ItemAlertMonitor] {channel_name} items: {item_count} (last: {last_count})")
            self.last_counts[channel_name] = item_count
            is_alerting = (item_count == last_count)
            if is_alerting and self.rfmanager.ravennest_is_online:
                alerts[channel_name] = "No item gain"
            else:
                alerts[channel_name] = True
        return alerts
        
    async def trigger_alert(self, name: str, reason: str):
        if reason == "No item gain":
            channel = self.rfmanager.get_channel(channel_name=name)
            if not channel.monitoring_paused:
                channel.queue_restart(90, label="Town is desynced; items stopped getting rewarded", reason=RestartReason.ITEM_DESYNC)
    
    async def resolve_alert(self, name):
        pass

class RAMUsageAlertMonitor(BatchAlertMonitor):
    def __init__(self, rfmanager: RFChannelManager):
        super().__init__(interval=60, timeout=10*60, alert_interval=60*60, name='RAMUsageAlertMonitor')
        self.rfmanager = rfmanager

    async def check_condition(self):
        working_set = await get_prometheus_instant("windows_process_working_set_private_bytes{process='Ravenfall'}")
        box_pids = await self.rfmanager.list_box_pids()
        processes: Dict[str, List[float]] = {}
        total_bytes = 0
        for metric in working_set:
            m = metric['metric']
            pid = m['process_id']
            bytes_usage = int(metric['value'][1])
            total_bytes += bytes_usage
            processes[pid] = bytes_usage
        processes_named: Dict[str, List[float]] = {}
        for name, pids in box_pids.items():
            for pid in pids:
                if pid in processes:
                    processes_named[name] = processes[pid]
                    break
        alerts = {}
        settings = get_settings()
        maximum_total_ravenfall_bytes = settings.max_ravenfall_total_mib * 1024 * 1024
        maximum_single_ravenfall_bytes = settings.max_ravenfall_mib * 1024 * 1024
        over_bytes = max(0, total_bytes - maximum_total_ravenfall_bytes)
        logger.debug(f"[RAMUsageAlertMonitor] Total usage: {total_bytes / 1024 / 1024} MiB ({over_bytes / 1024 / 1024} MiB over)")
        for name, bytes_used in sorted(processes_named.items(), key=lambda x: x[1], reverse=True):
            logger.debug(f"[RAMUsageAlertMonitor] {name} usage: {bytes_used / 1024 / 1024} MiB")
            if over_bytes > 0:
                alerts[name] = "Over maximum total RAM usage"
                over_bytes -= bytes_used
            elif bytes_used > maximum_single_ravenfall_bytes:
                alerts[name] = "Over maximum RAM usage"
            else:
                alerts[name] = True
        return alerts
        
    async def trigger_alert(self, name: str, reason: str):
        if reason is not None:
            channel = self.rfmanager.get_channel(channel_name=name)
            if not channel.monitoring_paused:
                channel.queue_restart(90, label="Town is using too much memory", reason=RestartReason.MEMORY_USE)

    async def resolve_alert(self, name):
        pass
