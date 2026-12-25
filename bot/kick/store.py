"""Each town channel's Kick login in the database (`KickAuth`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from bot.kick.api import KickError
from database.models import KickAuth
from database.session import get_async_session


class StoreError(KickError):
    """The database didn't work. Not its own error, which can hold the tokens."""


class _Hidden(str):
    """A token on its way to the database. aiosqlite logs every statement with its values."""

    def __repr__(self) -> str:
        return "'<hidden>'"


@dataclass(frozen=True)
class SavedLogin:
    kick_user_id: str
    name: str
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    scopes: tuple[str, ...]
    expires_at: float  # Unix time


async def load_login(kick_user_id: str) -> SavedLogin | None:
    try:
        async with get_async_session() as session:
            row = await session.get(KickAuth, int(kick_user_id))
            if row is None:
                return None
            return SavedLogin(
                kick_user_id=str(row.kick_user_id), name=row.login or "",
                access_token=row.access_token, refresh_token=row.refresh_token,
                scopes=tuple((row.scopes or "").split()),
                expires_at=row.expires_at.replace(tzinfo=timezone.utc).timestamp() if row.expires_at else 0.0,
            )
    except Exception as e:
        raise StoreError(f"couldn't read the saved Kick login ({type(e).__name__})") from None


async def save_login(login: SavedLogin) -> None:
    """Saves both tokens together: Kick replaces both on every refresh."""
    try:
        async with get_async_session() as session:
            row = await session.get(KickAuth, int(login.kick_user_id))
            if row is None:
                row = KickAuth(kick_user_id=int(login.kick_user_id))
                session.add(row)
            row.login = login.name
            row.access_token = _Hidden(login.access_token)
            row.refresh_token = _Hidden(login.refresh_token)
            row.scopes = " ".join(login.scopes)
            row.expires_at = datetime.fromtimestamp(login.expires_at, timezone.utc).replace(tzinfo=None)
    except Exception as e:
        raise StoreError(f"couldn't save the Kick login ({type(e).__name__})") from None
