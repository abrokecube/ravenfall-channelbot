"""Helpers carried over from ravenhelper-bot's ``utils/utils.py``.

ravenhelper-bot ran on twitchio; this bot runs on the vendored ``twitchAPI``.
Everything here is the helper's version of the function, with the twitchio
parts removed. Where this repo already has the same function, it is imported
from there instead of copied, so existing callers keep their behaviour:
``strjoin``/``strjoin_list``/``strenclose``/``strjoin_len``/``strextend``/
``strprefix``/``rm_words`` (``utils.strutils``), ``TimeSize``/
``format_seconds``/``format_timedelta`` (``utils.format_time``),
``SplitQuery``/``SplitWildcard``/``SplitFuzzyRatio``/``SplitResult``/
``split_arguments``, ``pl``/``pl2``/``truncate_sentence``/``unping``
(``utils.utils``), ``is_twitch_username`` (``utils.is_twitch_username``) and
``filter_username`` (``utils.filter_username``).

Two functions behave differently from this repo's copy of the same name and are
kept here under their helper names rather than changing the existing one:
``get_char_identifier`` (unpings the name) and ``get_item_split_query`` (a TTL
cache on the item list).

``is_bot_owner`` and ``get_user_cached`` had twitchio baked in; both are
rewritten for this repo's command framework and ``twitchAPI`` respectively.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterable, Awaitable, Iterable
from typing import TYPE_CHECKING, Any

import ravenpy
from async_lru import alru_cache

from bot.config import get_settings
from utils.filter_username import filter_username
from utils.format_time import TimeSize, format_seconds, format_timedelta
from utils.is_twitch_username import is_twitch_username
from utils.strutils import (
    rm_words,
    strenclose,
    strextend,
    strjoin,
    strjoin_len,
    strjoin_list,
    strprefix,
)
from utils.utils import (
    SplitFuzzyRatio,
    SplitQuery,
    SplitResult,
    SplitWildcard,
    pl,
    pl2,
    split_arguments,
    truncate_sentence,
    unping,
)

if TYPE_CHECKING:
    from twitchAPI.twitch import Twitch, TwitchUser

__all__ = [
    "SplitFuzzyRatio",
    "SplitQuery",
    "SplitResult",
    "SplitWildcard",
    "TimeSize",
    "filter_username",
    "format_seconds",
    "format_timedelta",
    "get_char_identifier",
    "get_item_split_query",
    "get_user_cached",
    "is_bot_owner",
    "is_twitch_username",
    "pl",
    "pl2",
    "rm_words",
    "split_arguments",
    "strenclose",
    "strextend",
    "strjoin",
    "strjoin_len",
    "strjoin_list",
    "strprefix",
    "truncate_sentence",
    "unping",
]

# Seconds the item split query stays cached (the helper used 30).
ITEM_QUERY_TTL_SECONDS = 30
# Seconds a looked-up Twitch user stays cached.
USER_CACHE_TTL_SECONDS = 60


def get_char_identifier(char: ravenpy.Character) -> str:
    """A character's name, index and level, as the helper's commands show it.

    Unlike ``utils.utils.get_char_identifier``, the name is unpinged, so that
    the characters in ``"Name (1, Lv50)"`` don't notify anyone.
    """
    char_name = unping(truncate_sentence(char.name, 40))
    if char_name == str(char.index):
        char_name = f"Character {char_name}"
    return f"{char_name} ({char.character_index}, Lv{char.combat_level})"


_item_split_query: SplitQuery | None = None
_item_split_query_expires = 0.0


def get_item_split_query(ttl: float = ITEM_QUERY_TTL_SECONDS) -> SplitQuery:
    """A fuzzy query over every item name, rebuilt when the TTL runs out.

    The helper cached this with ``cachetools.TTLCache(maxsize=1, ttl=30)``
    because ``refresh_items`` can change the item list under it.
    """
    global _item_split_query, _item_split_query_expires

    now = time.monotonic()
    if _item_split_query is None or now >= _item_split_query_expires:
        _item_split_query = SplitQuery(ravenpy.get_all_item_names())
        _item_split_query_expires = now + ttl
    return _item_split_query


def clear_item_split_query() -> None:
    """Drop the cached item query, so that the next call rebuilds it."""
    global _item_split_query, _item_split_query_expires
    _item_split_query = None
    _item_split_query_expires = 0.0


def is_bot_owner():
    """A predicate for ``checks(...)`` that only the bot's owner passes.

    ravenhelper-bot returned a twitchio guard, which compared
    ``os.getenv('OWNER_ID')``. This bot keeps that id in the settings, and its
    commands take plain predicates through ``checks``
    (``bot.commands.decorators.checks``), which wraps them in a
    ``FunctionCheck``:

        @checks(is_bot_owner())
        async def reload_items(self, ctx: CommandEvent): ...
    """

    def bot_owner(event) -> bool:
        """Bot owner"""
        owner_id = get_settings().owner_twitch_id
        if not owner_id:
            return False
        message = getattr(event, "message", event)
        author_id = getattr(message, "author_id", None)
        return author_id is not None and str(author_id) == str(owner_id)

    return bot_owner


def _first_of(users: Any) -> TwitchUser | None:
    """The first user in a list or other plain iterable."""
    if not users:
        return None
    if isinstance(users, Iterable):
        return next(iter(users), None)
    return users


async def _wait_first_user(users: Any) -> TwitchUser | None:
    """The first user from whatever ``get_users`` returned.

    ``Twitch.get_users`` is an async generator, but tests hand back a plain
    list or a coroutine over one, so accept all three.
    """
    if isinstance(users, AsyncIterable):
        async for user in users:
            return user
        return None
    if isinstance(users, Awaitable):
        users = await users
    return _first_of(users)


@alru_cache(maxsize=256, ttl=USER_CACHE_TTL_SECONDS)
async def _cached_user(
    twitch: Twitch,
    user_id: str | None,
    user_login: str | None,
) -> TwitchUser | None:
    users = (
        twitch.get_users(user_ids=[user_id])
        if user_id
        else twitch.get_users(logins=[user_login])
    )
    return await _wait_first_user(users)


def clear_user_cache() -> None:
    """Forget every cached Twitch user. For a test whose fake changes its answer."""
    _cached_user.cache_clear()


async def get_user_cached(
    twitch: Twitch,
    *,
    user_id: str | None = None,
    user_login: str | None = None,
) -> TwitchUser | None:
    """Look up a Twitch user by id or login, cached for a minute.

    ravenhelper-bot called ``twitchio.Client.fetch_users``; this uses
    ``Twitch.get_users``, like the rest of this repo (``twitchAPI.helper.first``
    is what ``main.py`` and the cogs use to take one user from it). The login
    drops any ``@`` and invisible tag characters and is lowercased first.
    Returns ``None`` when the lookup finds nothing, and when neither an id nor a
    login is given.

    The cache is keyed on the ``Twitch`` instance and the id or login, so pass
    the same instance to get the cached answer.
    """
    if user_login:
        user_login = filter_username(user_login).lower() or None
    if not user_id and not user_login:
        return None
    return await _cached_user(
        twitch, str(user_id) if user_id else None, user_login
    )
