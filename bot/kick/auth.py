"""Tokens: each town channel's login, and the app's own.

Everything here runs on the bot's main loop.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace

from bot.kick.api import (
    KickApi, KickError, KickLoginRefused, KickRateLimited, KickTokenRefused, KickUnavailable, KickUser, Tokens,
)
from bot.kick.store import SavedLogin, StoreError, load_login, save_login

logger = logging.getLogger(__name__)

# The rewards are asked for everywhere, so switching them on later doesn't need another login
SCOPES = ("user:read", "chat:write", "channel:rewards:read", "channel:rewards:write", "events:subscribe")
# Without these a login is no use
REQUIRED_SCOPES = ("user:read", "chat:write")

REFRESH_BEFORE_S = 600
# A token refused this soon after Kick gave it won't get better with another
JUST_REFRESHED_S = 60


class KickLoginNeeded(KickError):
    """Someone has to log in to the channel (again)."""


class ChannelLogin:
    """One town channel's login, refreshed when it's about to expire or Kick refuses it."""

    def __init__(self, api: KickApi, kick_user_id: str, town: str):
        self.api = api
        self.kick_user_id = str(kick_user_id)
        self.town = town
        self._saved: SavedLogin | None = None
        self._unsaved = False  # the tokens in memory are newer than the database's
        self._refused = ""  # why Kick refused the login
        self._refreshing: asyncio.Task[None] | None = None
        self._refreshed_at = float("-inf")

    @property
    def scopes(self) -> tuple[str, ...]:
        """What the login may do. Empty until `token` was asked for."""
        return self._saved.scopes if self._saved is not None else ()

    @property
    def refused(self) -> bool:
        return bool(self._refused)

    @property
    def works(self) -> bool:
        """Whether there's a login that can be used right now, as far as is known. From any thread."""
        saved = self._saved
        return (
            saved is not None and not self._refused and all(x in saved.scopes for x in REQUIRED_SCOPES)
            and saved.expires_at > time.time()
        )

    async def token(self, rejected: str | None = None) -> str:
        """An access token that should work.

        Args:
            rejected: The token Kick just refused, if any.

        Raises:
            KickLoginNeeded: There's no login, or Kick refused it.
            KickError: The token has expired and can't be refreshed right now.
        """
        if self._saved is None:
            loaded = await load_login(self.kick_user_id)
            if self._saved is None:  # or somebody else read it meanwhile, and may have refreshed it since
                self._saved = loaded
        saved = self._saved
        if saved is None:
            raise KickLoginNeeded(f"nobody has logged in to {self.town}'s Kick channel")
        if self._refused:
            raise KickLoginNeeded(self._refused)
        missing = [x for x in REQUIRED_SCOPES if x not in saved.scopes]
        if missing:
            raise KickLoginNeeded(f"the login may not {' or '.join(missing)}")
        was_rejected = rejected is not None and rejected == saved.access_token
        just_refreshed = time.monotonic() - self._refreshed_at < JUST_REFRESHED_S
        if was_rejected and just_refreshed:
            raise KickTokenRefused("Kick refuses a token it just gave")
        if was_rejected or (saved.expires_at - time.time() < REFRESH_BEFORE_S and not just_refreshed):
            try:
                await self.refresh()
            except (KickUnavailable, KickRateLimited, StoreError):
                if was_rejected or saved.expires_at <= time.time():
                    raise
                return saved.access_token  # still good for a few minutes
        assert self._saved is not None
        return self._saved.access_token

    async def refresh(self) -> None:
        """New tokens. Callers at the same time share one refresh, and none of them can interrupt it."""
        if self._refreshing is None or self._refreshing.done():
            self._refreshing = asyncio.create_task(self._refresh(), name=f"kick-refresh-{self.town}")
            # Everyone waiting may be cancelled; don't let asyncio complain that nobody looked
            self._refreshing.add_done_callback(lambda t: t.cancelled() or t.exception())
        await asyncio.shield(self._refreshing)

    async def _refresh(self) -> None:
        assert self._saved is not None
        try:
            tokens = await self.api.refresh(self._saved.refresh_token)
        except KickLoginRefused as e:
            # Another process (scripts/kick_say.py) may have refreshed it, which made ours the old one
            other = await load_login(self.kick_user_id)
            if other is None or other.refresh_token == self._saved.refresh_token or self._unsaved:
                self._refused = str(e)
                raise KickLoginNeeded(self._refused) from None
            self._saved = other
            if other.expires_at - time.time() >= REFRESH_BEFORE_S:
                self._refreshed_at = time.monotonic()
                return
            try:
                tokens = await self.api.refresh(other.refresh_token)
            except KickLoginRefused as e2:
                self._refused = str(e2)
                raise KickLoginNeeded(self._refused) from None
        saved = self._saved
        await self._use(replace(
            saved, access_token=tokens.access_token, refresh_token=tokens.refresh_token or saved.refresh_token,
            scopes=saved.scopes if tokens.scopes is None else tokens.scopes,
            expires_at=time.time() + tokens.expires_in,
        ))

    async def _use(self, login: SavedLogin) -> None:
        self._saved, self._refused = login, ""
        self._refreshed_at = time.monotonic()
        self._unsaved = True
        try:
            await self.save()
        except StoreError as e:
            logger.error(f"{self.town}: {e}. The login works until the bot stops; saving it is tried again")

    async def save(self) -> None:
        """Saves the tokens if that didn't work before."""
        if self._unsaved and self._saved is not None:
            login = self._saved
            await save_login(login)
            if self._saved is login:
                self._unsaved = False

    async def retry(self) -> None:
        """Tries a refused login once more: Kick's answer to a problem of its own can look the same."""
        reason, self._refused = self._refused, ""
        try:
            await self.refresh()
        except KickError:
            self._refused = self._refused or reason
            raise

    async def log_in(self, tokens: Tokens, user: KickUser) -> None:
        """Uses and saves a new login."""
        await self.settle()
        await self._use(SavedLogin(
            kick_user_id=self.kick_user_id, name=user.name, access_token=tokens.access_token,
            refresh_token=tokens.refresh_token, scopes=SCOPES if tokens.scopes is None else tokens.scopes,
            expires_at=time.time() + tokens.expires_in,
        ))

    async def settle(self) -> None:
        """Waits for a refresh that's under way, so its new tokens get saved."""
        if self._refreshing is not None and not self._refreshing.done():
            await asyncio.wait({self._refreshing})


class AppToken:
    """The app's own token, for the subscriptions."""

    def __init__(self, api: KickApi):
        self.api = api
        self._token = ""
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def token(self, rejected: str | None = None) -> str:
        async with self._lock:
            if not self._token or self._token == rejected or self._expires_at - time.time() < 60:
                tokens = await self.api.app_token()
                self._token, self._expires_at = tokens.access_token, time.time() + tokens.expires_in
            return self._token
