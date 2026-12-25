"""Who is viewing `/items`: a Twitch user's characters, answered over the site push channel.

The site's `/items` page asks for a login (`{"type": "lookup", "login", "k"}`
on its socket) and the site forwards it to the bot (`bot/sitepush.py`, protocol
4). The bot answers from RavenNest, never from a game query: login -> Twitch id
-> the user's characters (`utils.charutils.get_characters`), cached for a
minute per login, so a page reloaded or opened by many viewers costs one read.

What anyone can see for any login is what the helper commands already show in
chat (`?stats`, `?items`, `?recommend`): each character's levels, worn gear and
inventory. Credits are added only when the lookup carries `k`, the key a
`!stock all` link signs for its viewer's login (`sign_viewer_key`), good for
a day.

The reply:

    {"login": "someone",
     "credits": 1234,          # only with a good key
     "chars": [{"i": 1, "name": "Main", "combat": 87, "town": "sometown" | None,
                "lv": {"Attack": 80, ...},
                "worn": {"melee": "rune sword", "Helmet": ..., ...},
                "inv": {"iron ore": 12, ...}}]}

or `{"login", "error"}`. Item keys are lowercase item names, as in `items.json`
(`bot/itemref.py`), and the worn slots are `items.js`'s `wearSlot`: melee
weapons, bows and staves apart, then the armour and accessory item types.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import re
import time
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

CACHE_TTL_S = 60.0
CACHE_SIZE = 512
# A key is signed for the period it's made in and taken in the 4 after it: good for 24 to 30 hours.
KEY_PERIOD_S = 6 * 3600
KEY_PERIODS = 5
KEY_LENGTH = 8
LOGIN_RE = re.compile(r"^[a-z0-9][a-z0-9_]{2,24}$")
KEY_RE = re.compile(r"^[a-z2-7]{8}$")  # repeated in web/app.py
_KEY_CONTEXT = b"rf-items-viewer-key"

class LookupUnavailable(Exception):
    """Why a login can't be looked up right now, in words for the page."""


# (login) -> (twitch id, characters), or None when there's no such Twitch user.
# Raises `LookupUnavailable` when it can't tell.
FetchCharacters = Callable[[str], Awaitable["tuple[str, list[Any]] | None"]]
# (twitch id) -> the user's credits
ReadCredits = Callable[[str], Awaitable[int]]

_MELEE_TYPES = {"TwoHandedSword", "OneHandedSword", "TwoHandedAxe", "OneHandedAxe", "TwoHandedSpear"}
# Class gear's hoods, hats and masks go where a helmet does.
_HEAD_TYPES = {"Hat", "Mask", "HeadCovering"}
# Looks, worn over the gear that counts.
_LOOK_CATEGORIES = {"Cosmetic", "Skin"}
_SLOT_TYPES = {"Helmet", "Chest", "Leggings", "Gloves", "Boots", "Shield", "Ring", "Amulet"}
_MELEE_RE = re.compile(r"Sword|Axe|Spear|Katana|Dagger")


def key_secret(token: str) -> bytes:
    """The signing key for viewer keys, from the site push token (so it changes with it)."""
    return hmac.new(token.encode("utf-8"), _KEY_CONTEXT, hashlib.sha256).digest()


def _period(now: float | None) -> int:
    return int((time.time() if now is None else now) // KEY_PERIOD_S)


def _mac(secret: bytes, login: str, period: int) -> str:
    msg = f"{login.lower()}\n{period}".encode("utf-8")
    digest = hmac.new(secret, msg, hashlib.sha256).digest()
    return base64.b32encode(digest).decode("ascii").lower()[:KEY_LENGTH]


def sign_viewer_key(secret: bytes, login: str, *, now: float | None = None) -> str:
    """The key a `!stock all` link carries for `login`: 8 characters, for chat.

    It's only a signature. The period it was made in isn't in it:
    `check_viewer_key` tries the last few. Short is enough, since a key only
    shows a credit balance and the site limits lookups per IP.
    """
    return _mac(secret, login, _period(now))


def check_viewer_key(secret: bytes, login: str, key: str | None, *, now: float | None = None) -> bool:
    """Whether `key` was signed for `login` and hasn't expired."""
    if not key or not KEY_RE.match(key):
        return False
    period = _period(now)
    return any(hmac.compare_digest(key, _mac(secret, login, period - ago)) for ago in range(KEY_PERIODS))


def wear_slot(item: Any) -> str | None:
    """The slot an item fills on the `/items` page (`items.js` `wearSlot`)."""
    kind = getattr(getattr(item, "type", None), "name", None)
    if not kind or getattr(getattr(item, "category", None), "name", None) in _LOOK_CATEGORIES:
        return None
    if kind in _HEAD_TYPES:
        return "Helmet"
    if kind in _MELEE_TYPES or _MELEE_RE.search(kind):
        return "melee"
    if kind == "TwoHandedBow":
        return "bow"
    if kind == "TwoHandedStaff":
        return "staff"
    return kind if kind in _SLOT_TYPES else None


def _town(char: Any) -> str | None:
    info = (getattr(char, "_raw", None) or {}).get("sessionInfo")
    name = info.get("ownerUserName") if isinstance(info, dict) else None
    return name.lower() if isinstance(name, str) and name else None


def character_entry(char: Any) -> dict[str, Any]:
    """One character as the page reads it."""
    levels = {stat.skill.name: int(stat.level) for stat in getattr(char, "stats", [])}
    worn: dict[str, str] = {}
    # Every equipped item: ravenpy's `equipment` has no place for hoods, hats and masks.
    for item in getattr(char, "_equipment", None) or getattr(char, "equipment", None) or []:
        if item is None:
            continue
        slot = wear_slot(item.item)
        if slot:
            worn[slot] = item.item.name.lower()
    inv: dict[str, int] = {}
    for item in getattr(char, "items", []):
        if item.equipped or item.amount <= 0:
            continue
        key = item.item.name.lower()
        inv[key] = inv.get(key, 0) + int(item.amount)
    return {
        "i": int(char.character_index),
        "name": str(char.identifier),
        "combat": int(char.combat_level),
        "town": _town(char),
        "lv": levels,
        "worn": worn,
        "inv": inv,
    }


class ViewerLookup:
    """Answers the site's lookups.

    Args:
        fetch: Reads a login's Twitch id and characters (None: no such user).
        read_credits: Reads a Twitch user's credits.
        secret: The viewer key signing secret (`key_secret`).
        ttl: How long a login's characters are reused.
        clock: Monotonic time (tests).
    """

    def __init__(self, fetch: FetchCharacters, read_credits: ReadCredits, secret: bytes, *,
                 ttl: float = CACHE_TTL_S, clock: Callable[[], float] = time.monotonic):
        self.fetch = fetch
        self.read_credits = read_credits
        self.secret = secret
        self.ttl = ttl
        self.clock = clock
        # login -> (when, twitch id or None, the entries)
        self._cache: dict[str, tuple[float, str | None, list[dict[str, Any]]]] = {}
        self._inflight: dict[str, asyncio.Future[tuple[str | None, list[dict[str, Any]]]]] = {}

    async def _characters(self, login: str) -> tuple[str | None, list[dict[str, Any]]]:
        now = self.clock()
        hit = self._cache.get(login)
        if hit is not None and now - hit[0] < self.ttl:
            return hit[1], hit[2]
        pending = self._inflight.get(login)
        if pending is not None:
            return await asyncio.shield(pending)
        future: asyncio.Future[tuple[str | None, list[dict[str, Any]]]] = asyncio.get_running_loop().create_future()
        self._inflight[login] = future
        try:
            found = await self.fetch(login)
            result: tuple[str | None, list[dict[str, Any]]]
            if found is None:
                result = (None, [])
            else:
                twitch_id, chars = found
                entries = sorted((character_entry(c) for c in chars), key=lambda c: c["i"])
                result = (str(twitch_id), entries)
            if len(self._cache) >= CACHE_SIZE:
                self._cache = {k: v for k, v in self._cache.items() if now - v[0] < self.ttl}
                if len(self._cache) >= CACHE_SIZE:
                    self._cache.pop(next(iter(self._cache)))
            self._cache[login] = (now, *result)
            future.set_result(result)
            return result
        except BaseException as e:
            future.set_exception(e)
            future.exception()  # retrieved: nobody else may be waiting
            raise
        finally:
            del self._inflight[login]

    async def __call__(self, login: str, key: str | None = None) -> dict[str, Any]:
        login = (login or "").strip().lstrip("@").lower()
        if not LOGIN_RE.match(login):
            return {"login": login, "error": "That isn't a Twitch username."}
        try:
            twitch_id, chars = await self._characters(login)
        except LookupUnavailable as e:
            return {"login": login, "error": str(e)}
        except Exception:
            logger.warning("Viewer lookup for %s failed", login, exc_info=True)
            return {"login": login, "error": "Couldn't reach Ravenfall's API; try again soon."}
        if twitch_id is None:
            return {"login": login, "error": f"No Twitch user named {login}."}
        reply: dict[str, Any] = {"login": login, "chars": chars}
        if check_viewer_key(self.secret, login, key):
            try:
                reply["credits"] = int(await self.read_credits(twitch_id))
            except Exception:
                logger.warning("Couldn't read %s's credits", login, exc_info=True)
        return reply


def make_viewer_lookup(global_ctx: Any, token: str) -> ViewerLookup:
    """The bot's lookup: Twitch and RavenNest from `global_ctx`, credits from the database.

    Without Twitch it knows the users the bot has seen play, from the database.
    """
    from sqlalchemy import func, select

    from database.models import User, UserCredits
    from database.session import get_async_session
    from utils.charutils import get_characters
    from utils.helper_utils import get_user_cached

    async def seen_user_id(login: str) -> str | None:
        async with get_async_session() as session:
            result = await session.execute(
                # Negative ids are Kick users, who can have a Twitch user's name
                select(User.twitch_id).where(func.lower(User.name) == login, User.twitch_id > 0).limit(1)
            )
            twitch_id = result.scalar_one_or_none()
        return str(twitch_id) if twitch_id is not None else None

    async def fetch(login: str) -> tuple[str, list[Any]] | None:
        twitch = global_ctx.bot_twitch
        if twitch is not None:
            user = await get_user_cached(twitch, user_login=login)
            if user is None:
                return None
            user_id = user.id
        else:
            user_id = await seen_user_id(login)
            if user_id is None:
                raise LookupUnavailable(f"Can't look up {login} right now: the bot isn't connected to Twitch.")
        chars = await get_characters(twitch, global_ctx.ravennest, user_id=user_id)
        return user_id, list(chars or [])

    async def read_credits(twitch_id: str) -> int:
        async with get_async_session() as session:
            result = await session.execute(select(UserCredits.credits).where(UserCredits.user_id == int(twitch_id)))
            return int(result.scalar_one_or_none() or 0)

    return ViewerLookup(fetch, read_credits, key_secret(token))
