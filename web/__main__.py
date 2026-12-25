"""Runs the site: `python -m web` from the repo root.

Reads the bot's `.env` (`SITE_PORT`, `SITE_PUSH_PORT`, `SITE_PUSH_TOKEN`,
`SITE_PUBLIC_URL`, `SITE_DOCS_DIR`,
`AI_HELP_TRANSCRIPTS_DIR`, `AI_HELP_TRANSCRIPT_RETENTION_DAYS`, `KICK_ENABLED`). Both ports bind
to 127.0.0.1 only. Like the bot, it takes a single-instance lock and writes its
pid (to `site.pid`) for the watchdog.
"""

from dotenv import load_dotenv
load_dotenv()

import asyncio
import logging
import os
import sys

from utils.single_instance import acquire_single_instance

# Comes before the pid file, because the watchdog stops whichever pid is in it
if not acquire_single_instance("ravenfall-site"):
    sys.exit("The site is already running on this machine")

with open("site.pid", "w") as f:
    f.write(str(os.getpid()))

from aiohttp import web

from bot.clients.session import close_session
from bot.config import get_settings
from utils.logging_fomatter import setup_logging
from web.app import Site, SiteConfig
from web.kick import kick_webhook
from web.push import PushListener, PushStore

logger = logging.getLogger("web")


async def serve() -> None:
    settings = get_settings()
    if not settings.site_push_token:
        logger.warning("SITE_PUSH_TOKEN isn't set: the bot can't push, so live state stays unknown")
    store = PushStore()
    listener = PushListener(store, settings.site_push_token, settings.site_push_port)
    site = Site(
        SiteConfig(
            settings.ai_help_transcripts_dir, settings.ai_help_transcript_retention_days,
            docs_dir=settings.site_docs_path,
            public_url=settings.site_public_url, help_path=settings.site_help_path,
            items_path=settings.site_items_path,
        ),
        store,
        set_demand=listener.set_demand,
        lookup=listener.lookup,
        kick=kick_webhook(settings, listener.deliver),
    )
    runner = web.AppRunner(
        site.app(), access_log=logging.getLogger("web.access"),
        access_log_format='%{CF-Connecting-IP}i "%r" %s %b %Tfs',
    )
    await runner.setup()
    await listener.start()
    tcp = web.TCPSite(runner, "127.0.0.1", settings.site_port)
    await tcp.start()
    logger.info("Site on http://127.0.0.1:%s, transcripts in %s, documents in %s", settings.site_port,
                settings.ai_help_transcripts_dir, settings.site_docs_path)
    try:
        await asyncio.Event().wait()
    finally:
        await listener.stop()
        await runner.cleanup()
        await close_session()


def main() -> None:
    # Everything else goes to site.log too: the bot has ravenfall-bot.log open, and
    # on Windows neither process could rotate a file the other has open.
    setup_logging(level=logging.INFO, default_file="site.log", loggers_config={
        "web": {"filename": "site.log", "console_level": logging.INFO},
        "web.access": {"filename": "site_access.log", "console_level": logging.WARNING},
        "aiohttp": {"filename": "site.log", "console_level": logging.WARNING},
    })
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
