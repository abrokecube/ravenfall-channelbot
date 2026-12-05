"""Character lookup and argument splittings, carried over from ravenhelper-bot.

ravenhelper-bot's commands took twitchio ``commands.Context``; this bot's take
``CommandEvent`` (``ctx.message.author_id``, ``ctx.message.send(...)``). The
matching logic is unchanged, and so are the messages: twitchio's ``ctx.send`` is
a plain channel message, which is ``ctx.message.send`` here (``reply`` would
prefix the login). User lookups go through ``get_user_cached``, which uses this
repo's ``twitchAPI`` client instead of twitchio, so ``ctx`` only needs a
``message`` with ``author_id``, ``bot_twitch`` and ``send``.

The special names in ``search_user_characters`` read like this: a number is a
character index (1-based, with ``0`` meaning the first), ``all`` means every
character, a name is matched against the author's and then the named user's
characters, and anything left over comes back as ``leftover_args``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

import ravenpy
from async_lru import alru_cache

from utils.filter_username import filter_username
from utils.helper_utils import get_user_cached
from utils.is_twitch_username import is_twitch_username
from utils.utils import SplitQuery, SplitWildcard, split_arguments, strjoin

if TYPE_CHECKING:
    from twitchAPI.twitch import Twitch

    from bot.commands.events import CommandEvent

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
    rfapi: ravenpy.RavenNest, ctx: CommandEvent, user: str = ""
) -> list[ravenpy.Character] | None:
    """The author's characters, or a named user's, saying why when there are none."""
    if user and not is_twitch_username(user, True):
        await ctx.message.send(f"uuh {user} is not a valid username.")
        return None
    user = filter_username(user)
    if not user:
        user_chars = await get_characters(
            ctx.message.bot_twitch, rfapi, user_id=_author_id(ctx)
        )
        if user_chars is None:
            await ctx.message.send("uuh You dont exist??? om")
            return None
        if len(user_chars) == 0:
            await ctx.message.send("YEP You have no characters.")
            return None
        return user_chars

    user_chars = await get_characters(
        ctx.message.bot_twitch, rfapi, user_name=user
    )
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
) -> CharSearchResult | None:
    """Work out which character(s) a command's arguments name.

    Returns the matching characters and the arguments left after the name, or
    ``None`` when nothing matched (having replied with the reason).
    """
    include_user = False
    args_filtered = [x for x in args if x]
    force_username = False
    if args_filtered and is_twitch_username(args_filtered[0], True):
        include_user = True
        force_username = args_filtered[0][0] == "@"
        args_filtered[0] = filter_username(args_filtered[0])

    twitch = ctx.message.bot_twitch
    tasks = [
        get_characters(twitch, rfapi, user_id=_author_id(ctx)),
        get_characters(twitch, rfapi, user_name=args_filtered[0])
        if include_user
        else dummy(),
    ]

    author_chars, user_chars = await asyncio.gather(*tasks, return_exceptions=not DEBUG)
    author_char_names = [x.name for x in author_chars]
    user_char_names = [x.name for x in user_chars] if user_chars is not None else []

    if not args_filtered:
        if not author_chars:
            await ctx.message.send("uuh You have no characters.")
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
            await ctx.message.send("YEP You have no characters.")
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
