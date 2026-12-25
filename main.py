from dotenv import load_dotenv
load_dotenv()

import os
import sys
import asyncio
import logging

import ravenpy

from bot.commands.global_context import GlobalContext
from bot.commands.event_manager import EventManager
from bot.commands.event_sources import KickEventSource
from bot.commands.dispatchers import CommandDispatcher, TwitchRedeemDispatcher
from bot.commands.enums import Dispatcher

from bot.clients.session import close_session
from bot import sitepush
from bot.viewerlookup import make_viewer_lookup
from bot.config import check_helper_settings, get_settings, load_channels
from bot.kick.connection import KickConnection
from bot.kick.rewards import KickRewards
from bot.models import *
from bot.ravenfallmanager import RFChannelManager
from bot.twitchconnection import TwitchConnection
from database.models import update_schema
from utils.logging_fomatter import setup_logging
from bot.server import SomeEndpoints
# from bot.chat_system import ChatManager
from utils.single_instance import acquire_single_instance

# Comes before the pid file, because the watchdog stops whichever pid is in it
if not acquire_single_instance("ravenfall-channelbot"):
    sys.exit("The bot is already running on this machine")

with open('pid', 'w') as f:
    f.write(str(os.getpid()))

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
    'bot.helpers': {
        'filename': 'helpers.log',
        'console_level': logging.WARNING,
    },
    'bot.kick': {
        'filename': 'kick.log',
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

async def run():
    def handle_loop_exception(loop, context):
        exc = context.get("exception")
        if exc is None:
            logger.error("Caught async error: %s", context.get("message"))
            return
        logger.error("Caught async exception: %s (%s)", exc, context.get("message"), exc_info=exc)

    check_helper_settings(settings, channels)  # Stop here if where the helpers' data comes from isn't set up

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
    if settings.helper_registry_enabled:
        from bot.cogs.helpers import HelpersCog
        await event_manager.add_cog(HelpersCog)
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

    # The towns don't need Twitch: it connects in the background once they run
    rf_manager = RFChannelManager(channels, None, rf, global_ctx.channel_twitches)
    global_ctx.ravenfall_manager = rf_manager
    if not settings.disable_ravenfall_integration:
        await rf_manager.start()

    server = SomeEndpoints(rf_manager, None, settings.private_server_host, settings.private_server_port)
    await server.start()

    twitch_connection = TwitchConnection(global_ctx, event_manager, rf_manager, channels, settings)
    twitch_connection.start()
    # Kick connects in the background too, if it's on
    kick_connection = KickConnection(channels, settings)
    global_ctx.kick = rf_manager.kick = kick_connection
    kick_source = KickEventSource(kick_connection, rf_manager.identities, event_manager.command_prefixes)
    event_manager.add_event_source(kick_source)
    # Each gets every message in a task of its own, so a slow command holds up neither the town nor other chatters
    kick_connection.add_listener(kick_source.on_message)
    kick_connection.add_listener(rf_manager.event_kick_message)
    kick_connection.start()
    kick_rewards = KickRewards(global_ctx, event_manager, channels)
    global_ctx.kick_rewards = kick_rewards
    kick_rewards.start()

    try:
        while True:
            await asyncio.sleep(9999)
    except asyncio.CancelledError:
        logger.info("Bot is shutting down")
        # First, so what it's in the middle of can finish
        await asyncio.gather(kick_rewards.stop(), return_exceptions=True)
        for r in await asyncio.gather(twitch_connection.stop(), kick_connection.stop(), return_exceptions=True):
            if isinstance(r, Exception):
                logger.error(f"Error occurred while disconnecting: {r}")
        tasks = [rf_manager.stop(), event_manager.stop_all()]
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
