"""Fuzzy item-name search shared by the ported item and marketplace cogs.

ravenhelper-bot had the same ``search_item`` in both components: it ran
``thefuzz.process.extract(..., limit=7)`` and accepted a score over 80. This
bot caches a fuzzy query over every item name (``get_item_split_query``)
because ``refresh_items`` can change the list under it, so the search reuses
that query instead of rebuilding one per message.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import ravenpy

from utils.helper_utils import get_item_split_query, split_arguments

if TYPE_CHECKING:
    from ...commands.events import CommandEvent

SEARCH_SUCCESS_THRESHOLD = 80
MIN_SEARCH_THRESHOLD = 10


async def search_item(ctx: CommandEvent, query: str) -> ravenpy.Item | None:
    """The item a fuzzy name query means, or a reply saying why not.

    The shared query's threshold is lowered to the helper's 80 for the call and
    restored afterwards, so other users of the cached query keep their own.
    ``split_arguments`` is synchronous, so nothing else runs while it's changed.
    """
    item_name_full = query.strip()
    if item_name_full == '':
        await ctx.message.send("Please include an item name.")
        return None

    item_query = get_item_split_query()
    previous_threshold = item_query.match_threshold
    item_query.match_threshold = SEARCH_SUCCESS_THRESHOLD
    try:
        (result,) = split_arguments(item_name_full, item_query)
    finally:
        item_query.match_threshold = previous_threshold

    if result.text:
        return ravenpy.get_item(result.text)

    suggestions = ', '.join(
        name for name, score in result.match_results if score > MIN_SEARCH_THRESHOLD
    )
    if not suggestions:
        await ctx.message.send(f"No results for '{item_name_full}'")
    else:
        await ctx.message.send(
            f"Couldn't find '{item_name_full}', did you mean {suggestions}?"
        )
    return None
