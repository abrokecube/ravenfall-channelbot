"""Send one message to a town's Kick chat with its saved login, to see whether that works.

    python -m scripts.kick_say <town> <text>

The town is its channel_name in channels.json. The login must have been made already, on the page
the bot shows (docs/kick.md). It works while the bot runs too, and without KICK_ENABLED.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from dotenv import load_dotenv

from bot.clients.session import close_session
from bot.config import get_settings, load_channels
from bot.kick.api import KickApi
from bot.kick.auth import ChannelLogin
from bot.kick.connection import kick_channels
from bot.kick.sending import ChannelSender


async def say(town: str, text: str) -> int:
    settings = get_settings()
    if not settings.kick_client_id or not settings.kick_client_secret:
        print("KICK_CLIENT_ID and KICK_CLIENT_SECRET must be set in .env")
        return 2
    channels = {x.channel_name.lower(): x for x in kick_channels(load_channels("channels.json"))}
    channel = channels.get(town.lower())
    if channel is None:
        print(f"{town} isn't a Kick town in channels.json. Those are: {', '.join(channels) or 'none'}")
        return 2
    api = KickApi(settings.kick_client_id, settings.kick_client_secret)
    login = ChannelLogin(api, channel.kick_user_id, town.lower())
    sender = ChannelSender(api, login)
    worker = asyncio.create_task(sender.run())
    try:
        result = await sender.send(text)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await login.settle()
        await close_session()
    for message_id in result.message_ids:
        print(f"Posted message {message_id or '(Kick gave no id)'}")
    if not result.ok:
        print(f"Not sent ({result.status.value}): {result.error}")
    return 0 if result.ok else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Send one message to a town's Kick chat.")
    parser.add_argument("town")
    parser.add_argument("text", nargs="+")
    args = parser.parse_args()
    load_dotenv()
    sys.exit(asyncio.run(say(args.town, " ".join(args.text))))


if __name__ == "__main__":
    main()
