"""Character lookup and argument splittings, carried over from ravenhelper-bot.

ravenhelper-bot's commands took twitchio ``commands.Context``; this bot's take
``CommandEvent`` (``ctx.message.author_id``, ``ctx.message.send(...)``). The
matching logic is unchanged, and so are the messages: twitchio's ``ctx.send`` is
a plain channel message, which is ``ctx.message.send`` here (``reply`` would
prefix the login). User lookups go through ``get_user_cached``, which uses this
repo's ``twitchAPI`` client instead of twitchio, so ``ctx`` only needs a
``message`` with ``author_id``, ``bot_twitch`` and ``send``.

A message from Kick has no ``bot_twitch``. Its author's characters are those of the
Ravenfall account RavenNest has their Kick login on (``bot/identity.py``), and names
in it are Kick names first (``find_user``), for which ``g_ctx`` has to be given.

The special names in ``search_user_characters`` read like this: a number is a
character index (1-based, with ``0`` meaning the first), ``all`` means every
character, a name is matched against the author's and then the named user's
characters, and anything left over comes back as ``leftover_args``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING

import ravenpy
from async_lru import alru_cache
from sqlalchemy import select

from bot.commands.bans import find_user
from bot.commands.exceptions import CommandError
from bot.config import KICK
from bot.identity import chat_platform, current_user_id, kick_id_of
from database.models import KickIdentity
from database.session import get_async_session
from utils.filter_username import filter_username
from utils.helper_utils import get_user_cached
from utils.is_twitch_username import is_twitch_username
from utils.utils import SplitQuery, SplitWildcard, split_arguments, strjoin

if TYPE_CHECKING:
    from twitchAPI.twitch import Twitch

    from bot.commands.events import CommandEvent
    from bot.commands.global_context import GlobalContext

logger = logging.getLogger(__name__)

# ravenhelper-bot ran this with DEBUG = True, which let a failure to look up one
# character send the exception up. Keep that, so a game outage is not silent.
DEBUG = True


def match_identifier(chars: list[ravenpy.Character], target: str):
    """Find the character whose index or identifier matches ``target``.

    ``0`` and ``1`` both mean the first character, like ``!character 0`` and
    ``!character 1`` did in ravenhelper-bot.
    """
    for idx, char in enumerate(chars):
        char_id = {str(idx + 1)}
        if idx == 0:
            char_id.add("0")
        char_id.add(char.identifier.lower())

        if target.lower() in char_id:
            return char
    return None


@alru_cache(ttl=3)
async def get_characters(
    twitch: Twitch,
    rfapi: ravenpy.RavenNest,
    *,
    user_id: str | None = None,
    user_name: str | None = None,
) -> list[ravenpy.Character] | None:
    """All of a user's characters, looked up by Twitch id or by login.

    ``None`` means the user wasn't found; an empty list means they have no
    characters. Cached for three seconds, as in ravenhelper-bot, because the
    commands that call it look up the same user more than once per message.
    """
    if user_id is None:
        if not user_name:
            return None
        user = await get_user_cached(twitch, user_login=filter_username(user_name))
        if user is None:
            return None
        user_id = user.id

    tasks = [
        rfapi.get_character(user_id, "1"),
        rfapi.get_character(user_id, "2"),
        rfapi.get_character(user_id, "3"),
    ]
    user_chars = await asyncio.gather(*tasks, return_exceptions=not DEBUG)
    return [x for x in user_chars if isinstance(x, ravenpy.Character)]


@alru_cache(ttl=3)
async def get_account_characters(rfapi: ravenpy.RavenNest, account_id: str) -> list[ravenpy.Character]:
    """All characters of a Ravenfall account, whatever logins it has. Cached like ``get_characters``."""
    found = await asyncio.gather(*(rfapi._get(f"/Players/v2/{account_id}/{n}") for n in (1, 2, 3)))
    return [ravenpy.Character(data) for data in found if data]


async def get_user_id_characters(rfapi: ravenpy.RavenNest, user_id: str) -> list[ravenpy.Character] | None:
    """All characters of one of the bot's users. ``None`` when RavenNest hasn't said which account a Kick user has."""
    user_id = current_user_id(user_id)
    kick = kick_id_of(user_id)
    if kick is None:
        return await get_characters(None, rfapi, user_id=user_id)
    async with get_async_session() as session:
        account_id = await session.scalar(select(KickIdentity.account_id).where(KickIdentity.kick_id == kick.value))
    return await get_account_characters(rfapi, account_id) if account_id else None


_KICK_USER = re.compile(r"^@?[\w-]{3,30}$")
_WITH_PLATFORM = re.compile(r"^(?:kick|twitch):@?[\w-]+$", re.IGNORECASE)
NO_ACCOUNT_YET = ("I don't know your Ravenfall account yet. Play in one of my Kick towns for a minute, "
                  "then try again.")


def names_user(ctx: CommandEvent, text: str) -> bool:
    """Whether ``text`` can be a user's name in this chat."""
    if _WITH_PLATFORM.match(text):
        return True
    if chat_platform(ctx.message) == KICK:
        return bool(_KICK_USER.match(text))
    return is_twitch_username(text, True)


async def _author_characters(rfapi: ravenpy.RavenNest, ctx: CommandEvent) -> list[ravenpy.Character] | None:
    if chat_platform(ctx.message) == KICK:
        return await get_user_id_characters(rfapi, _author_id(ctx))
    return await get_characters(ctx.message.bot_twitch, rfapi, user_id=_author_id(ctx))


async def _named_characters(
    rfapi: ravenpy.RavenNest, ctx: CommandEvent, g_ctx: GlobalContext | None, name: str
) -> list[ravenpy.Character] | None:
    platform = chat_platform(ctx.message)
    if platform != KICK and not (g_ctx is not None and _WITH_PLATFORM.match(name)):
        return await get_characters(ctx.message.bot_twitch, rfapi, user_name=name)
    if g_ctx is None:
        return None
    try:
        user = await find_user(g_ctx, name, prefer=platform)
    except CommandError:
        return None
    return await get_user_id_characters(rfapi, user.user_id) if user.user_id else None


async def dummy(returns=None):
    return returns


class CharSearchResult:
    def __init__(self, chars: Iterable[ravenpy.Character], leftover: str):
        char_tuple = tuple(chars)
        self.chars = char_tuple
        self.characters = char_tuple
        self.leftover_args = leftover.split()


def _author_id(ctx: CommandEvent) -> str:
    return ctx.message.author_id


async def get_user_characters(
    rfapi: ravenpy.RavenNest, ctx: CommandEvent, user: str = "", *, g_ctx: GlobalContext | None = None
) -> list[ravenpy.Character] | None:
    """The author's characters, or a named user's, saying why when there are none."""
    if user and not names_user(ctx, user):
        await ctx.message.send(f"uuh {user} is not a valid username.")
        return None
    user = filter_username(user)
    if not user:
        user_chars = await _author_characters(rfapi, ctx)
        if user_chars is None and chat_platform(ctx.message) == KICK:
            await ctx.message.send(NO_ACCOUNT_YET)
            return None
        if user_chars is None:
            await ctx.message.send("uuh You dont exist??? om")
            return None
        if len(user_chars) == 0:
            await ctx.message.send("YEP You have no characters.")
            return None
        return user_chars

    user_chars = await _named_characters(rfapi, ctx, g_ctx, user)
    if user_chars is None:
        await ctx.message.send(f"YEP User '{user}' not found.")
        return None
    if len(user_chars) == 0:
        await ctx.message.send(f"YEP User '{user}' has no characters.")
        return None
    return user_chars


async def search_user_characters(
    rfapi: ravenpy.RavenNest,
    ctx: CommandEvent,
    *args: str,
    single_char_only: bool = False,
    author_chars_fallback: bool = False,
    all_chars_fallback: bool = False,
    g_ctx: GlobalContext | None = None,
) -> CharSearchResult | None:
    """Work out which character(s) a command's arguments name.

    Returns the matching characters and the arguments left after the name, or
    ``None`` when nothing matched (having replied with the reason).
    """
    include_user = False
    args_filtered = [x for x in args if x]
    force_username = False
    if args_filtered and names_user(ctx, args_filtered[0]):
        include_user = True
        force_username = args_filtered[0][0] == "@"
        args_filtered[0] = filter_username(args_filtered[0])

    tasks = [
        _author_characters(rfapi, ctx),
        _named_characters(rfapi, ctx, g_ctx, args_filtered[0])
        if include_user
        else dummy(),
    ]

    author_chars, user_chars = await asyncio.gather(*tasks, return_exceptions=not DEBUG)
    no_characters = "YEP You have no characters."
    if author_chars is None and chat_platform(ctx.message) == KICK:
        author_chars, no_characters = [], NO_ACCOUNT_YET
    author_char_names = [x.name for x in author_chars]
    user_char_names = [x.name for x in user_chars] if user_chars is not None else []

    if not args_filtered:
        if not author_chars:
            await ctx.message.send(
                "uuh You have no characters." if no_characters != NO_ACCOUNT_YET else NO_ACCOUNT_YET
            )
            return None
        if len(author_chars) > 1 and single_char_only:
            await ctx.message.send(
                "uuh Please specify a character name or index. "
                f"You have {strjoin(', ', *author_char_names, before_end=' and ')}."
            )
            return None
        return CharSearchResult(author_chars, "")

    username = ""
    if user_chars is not None:
        username = args_filtered[0]
    user_char_indexes = [str(x.index) for x in user_chars] if user_chars else []
    author_char_indexes = [str(x.index) for x in author_chars]
    if username and len(args_filtered) == 1:
        char_q = ""
        index_q = ""
        rest_q = ""
        if force_username:
            user_q = username
        else:
            result = split_arguments(
                args_filtered,
                SplitWildcard(),
                SplitQuery(author_char_names, optional=True),
            )
            user_q, char_q = [x.text for x in result]
    elif username:
        if not force_username:
            result = split_arguments(
                args_filtered,
                SplitQuery(author_char_names, optional=True),
                SplitQuery([username], optional=True),
                SplitQuery(user_char_names, optional=True),
                SplitQuery(user_char_indexes + author_char_indexes + ["all"], optional=True),
                SplitWildcard(),
            )
            achar_q, user_q, uchar_q, index_q, rest_q = [x.text for x in result]
            if (uchar_q and achar_q) or (achar_q and index_q == "all"):
                achar_q = ""
                user_q = args_filtered[0]
            char_q = achar_q or uchar_q
            if achar_q:
                user_q = ""
            rest_q_split = rest_q.split()
            if rest_q_split and rest_q_split[0] == username:
                user_q = username
                rest_q = " ".join(rest_q_split[1:])
        else:
            result = split_arguments(
                args_filtered,
                SplitWildcard(min_words=1),
                SplitQuery(user_char_names, optional=True),
                SplitQuery(user_char_indexes, optional=True),
                SplitWildcard(),
            )
            user_q, char_q, index_q, rest_q = [x.text for x in result]
    else:
        char_indexes = [str(x.index) for x in author_chars]
        result = split_arguments(
            args_filtered,
            SplitQuery(char_indexes + ["all"], optional=True),
            SplitQuery(author_char_names, optional=True),
            SplitWildcard(),
        )
        user_q = ""
        index_q, char_q, rest_q = [x.text for x in result]
    out_chars = []

    if index_q == "all":
        index_q = ""
        char_q = ""

    if author_chars_fallback and not user_chars:
        rest_q = strjoin(" ", username, rest_q)
        user_q = ""

    if user_q:
        if not user_chars:
            await ctx.message.send(f"YEP '{username}' has no characters.")
            return None
        if char_q:
            out_chars = [x for x in user_chars if x.name == char_q]
        elif index_q:
            out_chars = [x for x in user_chars if x.index == int(index_q)]
            if not out_chars:
                await ctx.message.send(
                    f"uuh User {username} doesn't have Character {index_q}. "
                    f"They do have {strjoin(', ', *user_char_names, before_end=' and ')}."
                )
                return None
        elif all_chars_fallback:
            out_chars = user_chars
        elif rest_q:
            await ctx.message.send(
                f"uuh No character by {username} named '{rest_q}'. "
                f"They do have {strjoin(', ', *user_char_names, before_end=' and ')}."
            )
            return None
        elif len(user_chars) > 1 and single_char_only:
            await ctx.message.send(
                "uuh Please specify a character name or index. "
                f"{username} has {strjoin(', ', *user_char_names, before_end=' and ')}."
            )
            return None
        else:
            out_chars = user_chars
    else:
        if not author_chars:
            await ctx.message.send(no_characters)
            return None
        if char_q:
            out_chars = [x for x in author_chars if x.name == char_q]
        elif index_q:
            out_chars = [x for x in author_chars if x.index == int(index_q)]
            if not out_chars:
                await ctx.message.send(
                    f"uuh You don't have Character {index_q}. "
                    f"You do have {strjoin(', ', *author_char_names, before_end=' and ')}."
                )
                return None
        elif all_chars_fallback:
            out_chars = author_chars
        elif rest_q:
            await ctx.message.send(
                f"uuh You don't have a character named '{rest_q}'. "
                f"You have {strjoin(', ', *author_char_names, before_end=' and ')}."
            )
            return None
        elif len(author_chars) > 1 and single_char_only:
            await ctx.message.send(
                "uuh Please specify a character name or index. "
                f"You have {strjoin(', ', *author_char_names, before_end=' and ')}."
            )
            return None
        else:
            out_chars = author_chars
    if single_char_only and len(out_chars) != 1:
        logger.warning(
            "single_char_only left %d characters: %r", len(out_chars), out_chars
        )
    if len(out_chars) == 0:
        await ctx.message.send("uuh Ravenfall servers may not be responding.")
        return None
    return CharSearchResult(out_chars, rest_q)
