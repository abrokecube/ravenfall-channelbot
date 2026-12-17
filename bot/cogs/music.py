"""Music cog: what the channel's stream plays, from borkedstream-music, or
from foobar2000 through beefweb where the music service has no stream for it."""

from __future__ import annotations

import logging

from ..clients import beefweb, music
from ..clients.music import NowPlaying
from ..commands.cog import Cog
from ..commands.decorators import command, cooldown
from ..commands.enums import BucketType
from ..commands.events import CommandEvent
from ..config import ConfigError, get_settings

logger = logging.getLogger(__name__)


def format_time(seconds: float) -> str:
    """`m:ss`, or `h:mm:ss` from an hour up."""
    seconds = max(int(seconds), 0)
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}"
    return f"{minutes}:{seconds:02}"


def format_now_playing(np: NowPlaying) -> str:
    if np.state == "stopped":
        return "Nothing is playing right now."
    song = np.title or ("" if np.station else "Unknown title")
    if np.artist:
        song = f"{song} by {np.artist}" if song else np.artist
    if np.album:
        song += f" from {np.album}"
    paused = " (paused)" if np.state == "paused" else ""
    if np.station:
        on = f"{np.station} (radio)"
        return (f"Now playing: {song} on {on}" if song else f"Now playing: {on}") + paused
    position = format_time(np.position)
    if np.duration > 0:
        position += f" / {format_time(np.duration)}"
    return f"Now playing: {song} [{position}]{paused}"


async def fetch_now_playing(channel: str) -> NowPlaying | None:
    """What `channel` plays, or None when the music service has no stream for it
    and beefweb isn't set up. Raises ConfigError when neither is set up."""
    settings = get_settings()
    if settings.music_url and settings.music_token:
        try:
            return await music.get_now_playing(channel)
        except music.UnknownStream:
            if not settings.beefweb_url:
                return None
    return await beefweb.get_now_playing()


class MusicCog(Cog):
    @command(name="nowplaying", aliases=["np", "song"])
    @cooldown(1, 5, BucketType.CHANNEL)
    async def now_playing(self, ctx: CommandEvent):
        """Show the currently playing song, artist, album, and position."""
        try:
            np = await fetch_now_playing(ctx.message.room_name)
        except ConfigError:
            await ctx.message.reply("Now playing isn't set up.")
            return
        except Exception:
            logger.warning("Couldn't get the song for %s", ctx.message.room_name, exc_info=True)
            await ctx.message.reply("Couldn't get the song right now.")
            return
        if np is None:
            await ctx.message.reply("There's no music on this channel.")
            return
        await ctx.message.reply(format_now_playing(np))
