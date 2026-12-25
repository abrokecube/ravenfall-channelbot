"""Asks Kick to send us each channel's chat, and again when it stopped.

Kick ends a subscription after a day of failed deliveries. Subscriptions this module doesn't know
are left alone.
"""

from __future__ import annotations

import logging
from typing import Awaitable, Callable, TypeVar

from bot.kick.api import KickApi, KickTokenRefused
from bot.kick.auth import AppToken
from bot.kick.events import CHAT_EVENT, CHAT_VERSION

logger = logging.getLogger(__name__)

# (event, version). Reward redemptions belong here once something handles them
WANTED: tuple[tuple[str, int], ...] = ((CHAT_EVENT, CHAT_VERSION),)

T = TypeVar("T")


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

    async def ensure(self, kick_user_id: str) -> list[str]:
        """Subscribes to what's missing for a channel. Returns the events that were."""
        have = {
            (x.event, x.version)
            for x in await self._with_token(lambda token: self.api.subscriptions(token, kick_user_id))
            if x.broadcaster_user_id == kick_user_id and x.method == "webhook"
        }
        missing = [x for x in self.wanted if x not in have]
        if missing:
            await self._with_token(lambda token: self.api.subscribe(token, kick_user_id, missing))
        return [name for name, _version in missing]
