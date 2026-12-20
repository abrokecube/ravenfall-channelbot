from twitchAPI.twitch import Twitch, TwitchUser
from twitchAPI.oauth import UserAuthenticationStorageHelper, UserAuthenticator
from twitchAPI.type import AuthScope, ChatEvent
from twitchAPI.chat import Chat, EventData, ChatMessage, ChatCommand
from twitchAPI.eventsub.websocket import EventSubWebsocket
from twitchAPI.chat.middleware import *
from twitchAPI.object.eventsub import ChannelPointsCustomRewardRedemptionAddEvent
from twitchAPI import helper
from twitchAPI.type import MissingScopeException, InvalidTokenException

from dotenv import load_dotenv
load_dotenv()

import os
import sys
import asyncio
from typing import List, Tuple
import logging

import ravenpy

from bot.commands.global_context import GlobalContext
from bot.commands.event_sources import TwitchAPIEventSource
from bot.commands.event_manager import EventManager
from bot.commands.dispatchers import CommandDispatcher, TwitchRedeemDispatcher
from bot.commands.enums import Dispatcher

from bot.clients.session import close_session
from bot import sitepush
from bot.viewerlookup import make_viewer_lookup
from bot.config import get_settings, load_channels
from bot.models import *
from bot.ravenfallmanager import RFChannelManager
from database.models import update_schema
from utils.logging_fomatter import setup_logging
from bot.server import SomeEndpoints
# from bot.chat_system import ChatManager
import database.utils as db_utils
from database.session import get_async_session
from utils.single_instance import acquire_single_instance

# Comes before the pid file, because the watchdog stops whichever pid is in it
if not acquire_single_instance("ravenfall-channelbot"):
    sys.exit("The bot is already running on this machine")

with open('pid', 'w') as f:
    f.write(str(os.getpid()))

TWITCH_APP_SCOPES = [
    AuthScope.USER_WRITE_CHAT
]
TWITCH_BOT_USER_SCOPES = [
    AuthScope.CHAT_READ,
    AuthScope.CHAT_EDIT,
    AuthScope.USER_BOT,
    AuthScope.USER_WRITE_CHAT,
    AuthScope.MODERATOR_MANAGE_ANNOUNCEMENTS,
]
TWITCH_CHANNEL_SCOPES = [
    AuthScope.CHANNEL_MANAGE_REDEMPTIONS,
    AuthScope.CHANNEL_BOT
]
logger_config = {
    'asyncio': {
        'console_level': logging.INFO,
    },
    'twitchAPI': {
        'filename': "twitchAPI.log",
        'console_level': logging.INFO,
    },
    'middleman': {
        'filename': "middleman.log",
        'console_level': logging.INFO,
    },
    'aiosqlite': {
        'filename': "database.log",
        'console_level': logging.INFO,
    },
    'new_message_processor': {
        'filename': "rfmsgproc.log",
        'console_level': logging.INFO,
    },
    'aiohttp.access': {
        'filename': "httpserver.log",
        'console_level': logging.WARNING,
    },
    'bot.server': {
        'filename': "httpserver.log",
        'console_level': logging.WARNING,
    },
    'utils.runshell': {
        'filename': "runshell.log",
        'console_level': logging.WARNING,
    },
    'bot.ravenfallloc': {
        'filename': 'rfloc.log',
        'console_level': logging.WARNING,
    },
    'bot.ravenfallchannel': {
        'filename': 'rfchannels.log',
        'console_level': logging.INFO,
    },
    'bot.ravenfallmanager': {
        'filename': 'rfchannels.log',
        'console_level': logging.INFO,
    },
    'bot.clients': {
        'filename': 'rfchannels.log',
        'console_level': logging.INFO,
    },
    'bot.streamquests': {
        'filename': 'streamquests.log',
        'console_level': logging.WARNING,
    },
    'bot.commands': {
        'filename': 'commands.log',
        'console_level': logging.INFO,
    },
    'bot.exchange': {
        'filename': 'exchange.log',
        'console_level': logging.INFO,
    },
    'bot.cogs.control': {
        'filename': 'control.log',
        'console_level': logging.INFO,
    },
    'bot.ai_help': {
        'filename': 'ai_help.log',
        'console_level': logging.INFO,
    },
    'bot.cogs.ai_help': {
        'filename': 'ai_help.log',
        'console_level': logging.INFO,
    },
}
logging_level_strs = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warn": logging.WARNING,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL
}
settings = get_settings()
log_level = settings.log_level
default_console_logging_level = logging_level_strs.get(log_level.lower(), "info")
setup_logging(level=default_console_logging_level, loggers_config=logger_config)
# Per-session AI help .log files, and a [session_id] prefix on ai_help.log lines.
from bot.ai_help.transcript import install_session_logging
install_session_logging()

logger = logging.getLogger(__name__)
if not log_level.lower() in logging_level_strs:
    logger.warning(f"Invalid logging level '{log_level}'")

channels = load_channels("channels.json")

async def setup_twitch(global_ctx: GlobalContext, event_manager: EventManager):
    async def get_twitch_auth_instance(user_id: int | str, user_name: Optional[str] = None, scopes: List[AuthScope] = TWITCH_CHANNEL_SCOPES) -> Twitch:
        save_new_tokens = True
        async with get_async_session() as session:
            access_token, refresh_token = await db_utils.get_tokens(session, user_id)
            if access_token is not None:
                save_new_tokens = False

        while True:
            twitch = await Twitch(settings.twitch_app_id, settings.twitch_app_secret, target_app_auth_scope=TWITCH_APP_SCOPES)
            if access_token is None:
                auth = UserAuthenticator(twitch, scopes, True)
                print(f"Auth scopes: {', '.join([x.value for x in scopes])}")
                print(f"Please authenticate with the Twitch account: {user_name or user_id}")
                result = await auth.authenticate(use_browser=False)
                if result is not None:
                    access_token, refresh_token = result
                else:
                    continue

            try:
                await twitch.set_user_authentication(access_token, scopes, refresh_token)
                user: TwitchUser | None = None
                if save_new_tokens:
                    user = await helper.first(twitch.get_users())
                    if isinstance(user, TwitchUser):
                        async with get_async_session() as session:
                            await db_utils.update_tokens(session, user.id, access_token, refresh_token, user.login)
            except MissingScopeException:
                print("Token is missing scopes")
                access_token = None
                refresh_token = None
                save_new_tokens = True
                continue
            except InvalidTokenException:
                print("Invalid token")
                access_token = None
                refresh_token = None
                save_new_tokens = True
                continue
            except Exception as e:
                print(f"Error setting user authentication: {e}")
                access_token = None
                refresh_token = None
                save_new_tokens = True
                continue
            
            if user is not None:
                if user.id == str(user_id):
                    return twitch
                else:
                    print("Token does not match user, please try again")
                    access_token = None
                    refresh_token = None
                    save_new_tokens = True
                    continue
            else:
                return twitch
                
    logger.info("Getting twitch info")
    twitch = await get_twitch_auth_instance(settings.bot_user_id or "", scopes=TWITCH_BOT_USER_SCOPES)

    logger.info("Initializing twitch chat instance")
    chat = await Chat(twitch, initial_channel=[x.channel_name for x in channels if x.on_twitch])
    twitch_user = await helper.first(twitch.get_users())
    
    global_ctx.bot_twitch = twitch
    global_ctx.twitch_chat = chat
    
    twitch_admin_uids = set((settings.bot_user_id, settings.owner_twitch_id))
    twitch_source = TwitchAPIEventSource(chat, twitch, {}, twitch_user, twitch_admin_uids)
    event_manager.add_event_source(twitch_source)
    
    async def redemption_callback(redemption: ChannelPointsCustomRewardRedemptionAddEvent):
        await twitch_source.on_channel_point_redemption(redemption.event)
        
    async def on_message(message: ChatMessage):
        manager = global_ctx.ravenfall_manager
        tasks = [twitch_source.on_message(message)]
        if manager:
            tasks.append(manager.event_twitch_message(message))
        # Run together, so a slow command can't make the town miss the reply it's watching for
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(result, Exception):
                logger.error(f"Error handling chat message: {result}", exc_info=result)

    async def on_ready(ready_event: EventData):
        logger.info("Twitch chat is ready")
        # READY comes again after each reconnect: register on_message once, not once per READY
        chat.unregister_event(ChatEvent.MESSAGE, on_message)
        chat.register_event(ChatEvent.MESSAGE, on_message)
        
    chat.register_event(ChatEvent.READY, on_ready)

    chat.start()
        
    twitches: Dict[str, Twitch] = {}
    twitch_source.channel_twitches = twitches
    global_ctx.channel_twitches = twitches
    
    twitch_eventsubs = []
    global_ctx._twitch_channel_eventsubs = twitch_eventsubs
    
    logger.info("Subscribing to twitch eventsub")
    for channel in channels:
        if channel.channel_points_redeems and channel.on_twitch:
            channel_twitch = await get_twitch_auth_instance(channel.channel_id, channel.channel_name, TWITCH_CHANNEL_SCOPES)
            twitches[channel.channel_id] = channel_twitch
            eventsub = EventSubWebsocket(channel_twitch)
            eventsub.start()
            try:
                await eventsub.listen_channel_points_custom_reward_redemption_add(
                    channel.channel_id,
                    redemption_callback,
                )
                logger.info(f"Listening for redeems in {channel.channel_name}")
                twitch_eventsubs.append(eventsub)
            except Exception as e:
                logger.error(f"Error listening for redeems in {channel.channel_name}: {e}", exc_info=True)
                await eventsub.stop()    

async def run():
    def handle_loop_exception(loop, context):
        exc = context.get("exception")
        if exc is None:
            logger.error("Caught async error: %s", context.get("message"))
            return
        logger.error("Caught async exception: %s (%s)", exc, context.get("message"), exc_info=exc)

    settings.multichat_url  # The bot can't run without multichat, so stop here if it isn't set

    logger.info("Setting up loop")
    loop = asyncio.get_event_loop()
    loop.set_exception_handler(handle_loop_exception)
    
    logger.info("Checking db")
    await update_schema()

    # Before the cogs, so the AI help service finds it when it starts
    sitepush.start_publisher(settings)
        
    rf = ravenpy.RavenNest(settings.ravenfall_api_user, settings.ravenfall_api_pass)
    asyncio.create_task(rf.login())
    
    # internal_chat = ChatManager()
    logger.info("Initializing event system")

    global_ctx = GlobalContext()
    await global_ctx.command_bans.load()
    event_manager = EventManager(global_ctx)
    command_dispatcher = CommandDispatcher(
        prefix=settings.bot_command_prefix, dispatcher_id=Dispatcher.Command
    )
    event_manager.add_dispatcher(command_dispatcher)
    helper_command_dispatcher = CommandDispatcher(
        prefix=settings.helper_command_prefix, dispatcher_id=Dispatcher.HelperCommand
    )
    event_manager.add_dispatcher(helper_command_dispatcher)
    twitch_redeem_dispatcher = TwitchRedeemDispatcher()
    event_manager.add_dispatcher(twitch_redeem_dispatcher)
    
    global_ctx.ravennest = rf
    if settings.site_push_token:
        # `/items` viewers' character lookups (RavenNest only, never the game)
        sitepush.set_lookup_handler(make_viewer_lookup(global_ctx, settings.site_push_token))

    from bot.cogs.help import HelpCog
    await event_manager.add_cog(HelpCog)
    
    if settings.command_testing:
        from bot.cogs.example import ExampleCog
        await event_manager.add_cog(ExampleCog)
    from bot.cogs.testing import TestingCog
    await event_manager.add_cog(TestingCog)
    from bot.cogs.redeem import RedeemCog
    await event_manager.add_cog(RedeemCog)
    from bot.cogs.redeem_rf import RedeemRFCog
    await event_manager.add_cog(RedeemRFCog)
    from bot.cogs.exchange import ExchangeCog
    await event_manager.add_cog(ExchangeCog)
    from bot.cogs.loot import LootCog
    await event_manager.add_cog(LootCog)
    from bot.cogs.tower_vote import TowerVoteCog
    await event_manager.add_cog(TowerVoteCog)
    from bot.cogs.autojoin_refund import AutoJoinRefundCog
    await event_manager.add_cog(AutoJoinRefundCog)
    from bot.cogs.control import ControlCog
    await event_manager.add_cog(ControlCog)
    from bot.cogs.command_bans import CommandBansCog
    await event_manager.add_cog(CommandBansCog)
    from bot.cogs.ai_help import AiHelpCog
    await event_manager.add_cog(AiHelpCog)
    from bot.cogs.game import GameCog
    await event_manager.add_cog(GameCog, rf_webops_url=settings.webops_url)
    from bot.cogs.info import InfoCog
    await event_manager.add_cog(InfoCog)
    from bot.cogs.bot import BotStuffCog
    await event_manager.add_cog(BotStuffCog, watcher_urls=settings.watcher_urls)
    from bot.cogs.music import MusicCog
    await event_manager.add_cog(MusicCog)
    from bot.cogs.debug import DebugCog
    await event_manager.add_cog(DebugCog)

    # ravenhelper-bot: characters
    from bot.cogs.helper.characters import HelperCharactersCog
    await event_manager.add_cog(HelperCharactersCog)
    # ravenhelper-bot: reminders, small talk
    from bot.cogs.helper.reminders import ReminderCog
    await event_manager.add_cog(ReminderCog)
    from bot.cogs.helper.smalltalk import SmallTalkCog
    await event_manager.add_cog(SmallTalkCog)
    # ravenhelper-bot: text, info, items, market
    from bot.cogs.helper.text import HelperTextCog
    await event_manager.add_cog(HelperTextCog)
    from bot.cogs.helper.raveninfo import HelperRavenInfoCog
    await event_manager.add_cog(HelperRavenInfoCog)
    from bot.cogs.helper.items import HelperItemsCog
    await event_manager.add_cog(HelperItemsCog)
    from bot.cogs.helper.market import HelperMarketCog
    await event_manager.add_cog(HelperMarketCog)

    # Every command is registered now: save the list the site shows at /help
    await event_manager.cogs["HelpCog"].publish_site_help()
    # And every item for /items, again whenever RavenNest's items or the prices change
    from bot.itemref import keep_item_reference
    item_reference_task = asyncio.create_task(keep_item_reference(), name="item-reference")
    # And their pictures, from RavenNest's repository
    from bot.itempictures import keep_item_pictures
    item_pictures_task = asyncio.create_task(keep_item_pictures(), name="item-pictures")

    await setup_twitch(global_ctx, event_manager)

    rf_manager = RFChannelManager(channels, global_ctx.twitch_chat, rf, global_ctx.channel_twitches)
    if not settings.disable_ravenfall_integration:
        await rf_manager.start()

    global_ctx.ravenfall_manager = rf_manager

    server = SomeEndpoints(rf_manager, None, settings.private_server_host, settings.private_server_port)
    await server.start()

    try:
        while True:
            await asyncio.sleep(9999)
    except asyncio.CancelledError:
        logger.info("Bot is shutting down")
        try:
            global_ctx.twitch_chat.stop()
        except Exception as e:  # e.g. TimeoutError: carry on shutting the rest down
            logger.error(f"Error stopping twitch chat: {e}")
        tasks = []
        for twitch in global_ctx.channel_twitches.values():
            tasks.append(twitch.close())
        for eventsub in global_ctx._twitch_channel_eventsubs:
            tasks.append(eventsub.stop())
        tasks.append(rf_manager.stop())
        tasks.append(global_ctx.bot_twitch.close())
        tasks.append(event_manager.stop_all())
        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for r in results:
                if isinstance(r, Exception):
                    logging.error(f"Error occurred while shutting down: {r}")
        finally:
            await sitepush.stop_publisher()
            await close_session()

if __name__ == "__main__":
    asyncio.run(run())
