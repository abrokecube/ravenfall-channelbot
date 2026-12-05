"""Marketplace answers carried over from ravenhelper-bot's
``components/marketplace.py``: listings for one item and the newest, oldest,
cheapest and most expensive listings, paged.
"""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone

import ravenpy

from ...commands.cog import Cog
from ...commands.decorators import command, parameter
from ...commands.enums import Prefixes
from ...commands.events import CommandEvent
from utils.helper_utils import (
    format_timedelta,
    pl,
    split_arguments,
    strjoin,
    truncate_sentence,
)
from utils.utils import SplitQuery, SplitWildcard
from .itemsearch import search_item

# Which sort each invoked name (the group's or the subcommand's alias) picks.
_NEWEST = ("newest", "new", "time", "recent", "latest", "list")
_OLDEST = ("oldest", "old", "time_reverse")
_CHEAPEST = ("price", "cheapest", "cheap")
_EXPENSIVE = ("price_reverse", "expensive")


# The group's aliases and the subcommand's aliases, combined as multi-word
# names: `?market list`, `?buy cheapest`, `?marketplace oldest`, ...
_MARKET_GROUP_NAMES = ("market", "marketplace", "buy")
_MARKET_SORTS = (
    "list", "time", "newest", "new", "recent", "latest",
    "time_reverse", "oldest", "old",
    "price", "cheapest", "cheap",
    "price_reverse", "expensive",
)
_MARKET_LIST_ALIASES = [
    f"{group} {sort}"
    for group in _MARKET_GROUP_NAMES
    for sort in _MARKET_SORTS
    if (group, sort) != ("market", "list")
]


class HelperMarketCog(Cog):
    """Marketplace lookups: one item's listings and the paged listing list."""

    default_dispatchers = Prefixes.HELPER

    help_doc = """
    Browse live Ravenfall marketplace listings from the RavenNest API.

    - **Single item:** `?market <item>` shows all current listings for an item, cheapest first.
    - **Browse all listings:** `?market list` (newest), `?market oldest`, `?market cheapest`, and `?market expensive` show 5 listings per page (append a page number, e.g. `?market cheapest 2`).
    - **Show sellers:** Add `inspect` before the item name or page number (e.g. `?market inspect rune sword` or `?market list inspect 2`) to include who listed each item.
    """

    async def search_item(self, ctx: CommandEvent, query: str) -> ravenpy.Item | None:
        """The item a fuzzy name query means, or a reply saying why not."""
        return await search_item(ctx, query)

    @command(
        name="market",
        aliases=["marketplace", "buy"],
    )
    @parameter("item_name", greedy=True)
    async def market(self, ctx: CommandEvent, item_name: str = ""):
        """Show current marketplace listings for an item, sorted cheapest first.

        Put `inspect` before the item name to also look up each seller
        (e.g. `?market inspect rune sword`).

        Args:
            item_name: Item name to search for, optionally prefixed with `inspect`.
        """
        item_name_args = item_name.split()
        inspect_items = False
        if item_name_args and item_name_args[0] == "inspect":
            item_name_args.pop(0)
            inspect_items = True

        item = await self.search_item(ctx, " ".join(item_name_args))
        if not item:
            return
        market_items = await self.g_ctx.ravennest.get_marketplace()
        item_results = list(filter(lambda x: x.item == item, market_items))
        if len(item_results) == 0:
            await ctx.message.send(
                f"{item.name} was not found in the marketplace.", me=True
            )
            return

        items_sorted = sorted(item_results, key=lambda x: x.amount, reverse=True)
        items_sorted = sorted(items_sorted, key=lambda x: x.price_per_item)

        item_owners = [''] * len(items_sorted)
        if inspect_items:
            item_owners = await self.get_item_owners(items_sorted)

        now = datetime.now(timezone.utc)
        items_str_list = []
        for owner, market_item in zip(item_owners, items_sorted):
            age_formatted = format_timedelta(now - market_item.created, max_terms=2)
            item_by = ""
            if inspect_items and owner:
                item_by = f" by {owner.user_name}: {truncate_sentence(owner.identifier, 20)}"
            items_str_list.append(
                f'{market_item.price_per_item:,}c ({market_item.amount:,}, {age_formatted} ago{item_by})'
            )
        await ctx.message.send(
            f"{pl(len(items_sorted), 'listing')} of {item.name} found: "
            f"{strjoin(', ', *items_str_list)}",
            me=True,
        )

    async def get_item_owners(self, items_sorted) -> tuple:
        """Look up the character selling each listing, in parallel."""
        item_owners = []
        char_ids = {}
        for market_item in items_sorted:
            char_ids[market_item.seller_char_id] = ''
        char_tasks = [self.g_ctx.ravennest.get_character_from_id(x) for x in char_ids.keys()]
        task_results = await asyncio.gather(*char_tasks)
        for result in task_results:
            if result is not None:
                char_ids[result.char_id] = result
        for market_item in items_sorted:
            owner_char = char_ids[market_item.seller_char_id]
            item_owners.append(owner_char)
        return tuple(item_owners)

    @command(
        name="market list",
        aliases=_MARKET_LIST_ALIASES,
    )
    @parameter("args", greedy=True)
    async def market_list(self, ctx: CommandEvent, args: str = ""):
        """Browse all marketplace listings, 5 per page.

        Choose a sort with the subcommand: `?market list` (newest),
        `?market oldest`, `?market cheapest`, or `?market expensive`. Add
        `inspect` to show sellers and a number to pick a page.

        Args:
            args: Optional `inspect` keyword and/or page number (starts at 1).
        """
        market_items = await self.g_ctx.ravennest.get_marketplace()
        invoked_with = ctx.invoked_with.lower().split()[-1]
        if invoked_with in _NEWEST:
            title = "Newest listings"
            sorted_items = sorted(market_items, key=lambda x: x.created, reverse=True)
        elif invoked_with in _OLDEST:
            title = "Oldest listings"
            sorted_items = sorted(market_items, key=lambda x: x.created)
        elif invoked_with in _CHEAPEST:
            title = "Cheapest listings"
            sorted_items = sorted(market_items, key=lambda x: x.price_per_item)
        elif invoked_with in _EXPENSIVE:
            title = "Most expensive listings"
            sorted_items = sorted(market_items, key=lambda x: x.price_per_item, reverse=True)
        else:
            raise ValueError(f"unknown sort '{invoked_with}'")

        arg_result = split_arguments(
            args.split(),
            SplitQuery(['inspect'], optional=True),
            SplitWildcard(),
        )
        inspect_q, page_q = [x.text or '' for x in arg_result]
        page = 1
        if page_q:
            if not page_q.isdigit():
                await ctx.message.send(f"uuh {page_q} is not a page number")
                return
            page = int(page_q)
        inspect_items = bool(inspect_q)

        items_per_page = 5
        max_pages = math.ceil(len(market_items)/items_per_page)
        if page < 1:
            await ctx.message.send("uuh Page number starts at 1")
            return
        elif page > max_pages:
            await ctx.message.send(f"uuh There are only {max_pages} pages")
            return

        sorted_sliced = sorted_items[(page-1)*items_per_page:page*items_per_page]

        item_owners = [''] * len(sorted_sliced)
        if inspect_items:
            item_owners = await self.get_item_owners(sorted_sliced)

        items_str = []
        for owner, item in zip(item_owners, sorted_sliced):
            time_delta = format_timedelta(datetime.now(timezone.utc) - item.created, max_terms=2)
            item_by = ""
            if inspect_items:
                item_by = f" by {owner.user_name}: {truncate_sentence(owner.identifier, 20)}"

            item_str = f"{item.item.name}: {item.price_per_item:,}c ("
            if item.amount > 1:
                item_str += f"{item.amount:,} available, "
            item_str += f"{time_delta} ago{item_by})"
            items_str.append(item_str)
        out_str = f"{title} ✦ Page {page}/{max_pages} ✦ {' • '.join(items_str)}"
        await ctx.message.send(out_str, me=True)
