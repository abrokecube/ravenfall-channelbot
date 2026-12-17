"""Client for borkedstream-music, the music player of the two streams.

The service is set by MUSIC_URL and MUSIC_TOKEN. Each stream is named after
its Twitch channel, so a command asks for the channel it was sent in. The
service lists its calls at `<MUSIC_URL>/docs`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import aiohttp

from ..config import ConfigError, get_settings
from .session import get_session

_TIMEOUT = aiohttp.ClientTimeout(total=5)


@dataclass(frozen=True)
class NowPlaying:
    state: str
    """`playing`, `paused` or `stopped`."""
    title: str = ""
    artist: str = ""
    album: str = ""
    position: float = 0.0
    duration: float = 0.0
    """Seconds. 0 or less when unknown, as for a stream."""
    station: str = ""
    """The radio station's name when one plays. Then title and artist are what it says it plays."""


class UnknownStream(Exception):
    """The music service has no stream for this channel."""


async def get_now_playing(channel: str) -> NowPlaying:
    """Asks the music service what `channel`'s stream plays.

    Raises ConfigError when MUSIC_URL or MUSIC_TOKEN isn't set, and UnknownStream
    when the service has no such stream."""
    settings = get_settings()
    if not settings.music_url or not settings.music_token:
        raise ConfigError("MUSIC_URL and MUSIC_TOKEN must be set")
    url = f"{settings.music_url}/api/v1/streams/{quote(channel.lower(), safe='')}/now"
    headers = {"Authorization": f"Bearer {settings.music_token}"}
    async with get_session().get(url, headers=headers, timeout=_TIMEOUT) as response:
        if response.status == 404:
            raise UnknownStream(channel)
        response.raise_for_status()
        data = await response.json()
    return parse_now(data)


def parse_now(data: dict[str, Any]) -> NowPlaying:
    """A NowPlaying from the service's `GET /streams/{stream}/now`."""
    track = data.get("track")
    if not track or data.get("stopped"):
        return NowPlaying(state="stopped")
    state = "paused" if data.get("paused") else "playing"

    if track.get("kind") == "station":
        live = data.get("live") or {}
        return NowPlaying(
            state=state,
            title=live.get("title") or "",
            artist=live.get("artist") or "",
            station=track.get("title") or "Unknown station",
        )

    # Positions are those of the file. Silence at either end is skipped, so the
    # track runs from starts_at to ends_at (or the file's end).
    position = float(data.get("position") or 0)
    if state == "playing" and not data.get("opening") and data.get("position_at"):
        # `now` and `position_at` are both the service's clock.
        position += max(float(data.get("now") or 0) - float(data["position_at"]), 0)
    start = float(data.get("starts_at") or 0)
    end = data.get("ends_at") or track.get("duration") or 0
    duration = max(float(end) - start, 0)
    position = max(position - start, 0)
    if duration > 0:
        position = min(position, duration)
    return NowPlaying(
        state=state,
        title=track.get("title") or "",
        artist=track.get("artist") or track.get("albumartist") or "",
        album=track.get("album") or "",
        position=position,
        duration=duration,
    )
