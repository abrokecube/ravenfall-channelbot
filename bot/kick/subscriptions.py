"""Asks Kick to send us each channel's chat (and its reward redemptions, in towns that use rewards),
and again when it stopped.

Kick ends a subscription after a day of failed deliveries. Subscriptions this module doesn't know
are left alone.
"""

from __future__ import annotations

import logging
from typing import Awaitable, Callable, TypeVar

from bot.kick.api import KickApi, KickTokenRefused
from bot.kick.auth import AppToken
from bot.config import ChannelConfig
from bot.kick.events import CHAT_EVENT, CHAT_VERSION, REDEMPTION_EVENT, REDEMPTION_VERSION

logger = logging.getLogger(__name__)

# (event, version)
WANTED: tuple[tuple[str, int], ...] = ((CHAT_EVENT, CHAT_VERSION),)
# Also for towns with `channel_points_redeems` (bot/kick/rewards.py)
WANTED_WITH_REWARDS: tuple[tuple[str, int], ...] = ((REDEMPTION_EVENT, REDEMPTION_VERSION),)

T = TypeVar("T")


def extra_events(channel: ChannelConfig) -> tuple[tuple[str, int], ...]:
    """The events a town needs besides `WANTED`."""
    return WANTED_WITH_REWARDS if channel.channel_points_redeems else ()


class Subscriptions:
    def __init__(self, api: KickApi, app: AppToken, wanted: tuple[tuple[str, int], ...] = WANTED):
        self.api = api
        self.app = app
        self.wanted = wanted

    async def _with_token(self, call: Callable[[str], Awaitable[T]]) -> T:
        token = await self.app.token()
        try:
            return await call(token)
        except KickTokenRefused:
            return await call(await self.app.token(rejected=token))

    async def ensure(self, kick_user_id: str, extra: tuple[tuple[str, int], ...] = ()) -> list[str]:
        """Subscribes to what's missing for a channel: `wanted`, and `extra`. Returns the events that were."""
        have = {
            (x.event, x.version)
            for x in await self._with_token(lambda token: self.api.subscriptions(token, kick_user_id))
            if x.broadcaster_user_id == kick_user_id and x.method == "webhook"
        }
        added: list[str] = []
        # Asked for apart, so that chat doesn't depend on Kick accepting the rest
        for events in (self.wanted, extra):
            missing = [x for x in events if x not in have]
            if missing:
                await self._with_token(lambda token: self.api.subscribe(token, kick_user_id, missing))
                added += [name for name, _version in missing]
        return added
