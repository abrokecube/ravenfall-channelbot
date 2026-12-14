"""Item answers carried over from ravenhelper-bot's ``components/items.py``.

Gathering-level lists, item lookup, crafting requirements, recipe uses, a plain
name search and the item's value (vendor sell and buy prices, marketplace range). ``?fetchitems`` refetches RavenNest's item
table and stays restricted to the bot owner.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import timedelta

import ravenpy
from ravenpy import Skills

from ...commands.cog import Cog
from ...commands.checks import FunctionCheck
from ...commands.decorators import checks, command, parameter
from ...commands.enums import Prefixes
from ...commands.events import CommandEvent
from utils import langstuff
from utils.helper_utils import (
    TimeSize,
    clear_item_split_query,
    format_seconds,
    is_bot_owner,
    pl,
    strenclose,
    strextend,
    strjoin,
    strjoin_len,
)
from utils.routines import routine
from ...itemref import publish_site_items
from .itemsearch import search_item

MIN_SEARCH_THRESHOLD = 10
MAX_MSG_LENGTH = 485

logger = logging.getLogger(__name__)

# Owner-only, hidden from the help listing for everyone else.
_OWNER_ONLY = FunctionCheck(is_bot_owner())
_OWNER_ONLY.hide_in_help = True

# Seconds the gathering lists stay cached, as with the helper's 15 s TTLCache.
LIST_TTL_SECONDS = 15
_list_cache: dict[str, tuple[float, str]] = {}


def clear_item_list_cache() -> None:
    """Drop the cached gathering lists, so that the next call rebuilds them."""
    _list_cache.clear()


def _cached_list(key: str, build) -> str:
    now = time.monotonic()
    cached = _list_cache.get(key)
    if cached is not None and now < cached[0]:
        return cached[1]
    value = build()
    _list_cache[key] = (now + LIST_TTL_SECONDS, value)
    return value


def get_wood() -> str:
    def build() -> str:
        wood_stuff = sorted(
            (x for x in ravenpy.get_all_items() if x.drop_skill == Skills.Woodcutting),
            key=lambda x: x.drop_level,
        )
        return ' • '.join(
            f"{x.name.replace(' Logs', '')} - {x.drop_level}" for x in wood_stuff
        )

    return _cached_list("wood", build)


def get_fish() -> str:
    def build() -> str:
        fish_stuff = sorted(
            (x for x in ravenpy.get_all_items() if x.drop_skill == Skills.Fishing),
            key=lambda x: x.drop_level,
        )
        return ' • '.join(
            f"{x.name.replace('Raw ', '')} - {x.drop_level}" for x in fish_stuff
        )

    return _cached_list("fish", build)


def get_crops() -> str:
    def build() -> str:
        farm_stuff = sorted(
            (x for x in ravenpy.get_all_items() if x.drop_skill == Skills.Farming),
            key=lambda x: x.drop_level,
        )
        return ' • '.join(f"{x.name} - {x.drop_level}" for x in farm_stuff)

    return _cached_list("crops", build)


def get_forage() -> str:
    def build() -> str:
        gather_stuff = sorted(
            (x for x in ravenpy.get_all_items() if x.drop_skill == Skills.Gathering),
            key=lambda x: x.drop_level,
        )
        return ' • '.join(f"{x.name} - {x.drop_level}" for x in gather_stuff)

    return _cached_list("forage", build)


def get_ores() -> str:
    def build() -> str:
        mining_stuff = sorted(
            (x for x in ravenpy.get_all_items() if x.drop_skill == Skills.Mining),
            key=lambda x: x.drop_level,
        )
        return ' • '.join(
            f"{x.name.replace(' Ore', '')} - {x.drop_level}" for x in mining_stuff
        )

    return _cached_list("ores", build)


# RavenNest's /api/vendor lists the whole stock (about 200 KB), so ?value and ?vendor reuse one answer for a while.
VENDOR_CACHE_SECONDS = 60
_vendor_cache: tuple[float, list[ravenpy.VendorStockItem]] | None = None


async def get_vendor_stock(rf: ravenpy.RavenNest) -> list[ravenpy.VendorStockItem]:
    """The vendor's stock from RavenNest, cached for ``VENDOR_CACHE_SECONDS``."""
    global _vendor_cache
    now = time.monotonic()
    if _vendor_cache is not None and now - _vendor_cache[0] < VENDOR_CACHE_SECONDS:
        return _vendor_cache[1]
    stock = await rf.get_vendor_stock()
    _vendor_cache = (now, stock)
    return stock


def clear_vendor_cache() -> None:
    global _vendor_cache
    _vendor_cache = None


def _vendor_text(item: ravenpy.Item, vendor) -> str:
    """The vendor's buy price and stock for the item, from RavenNest's vendor stock.

    The vendor lists an item once per enchantment; the plain copies come first.
    """
    if isinstance(vendor, BaseException):
        logger.warning("Vendor lookup failed: %r", vendor)
        return "Vendor price unavailable."
    rows = sorted(
        (x for x in vendor if x.item_id == item.id),
        key=lambda x: x.enchantment is not None,
    )
    if not rows:
        return "Not sold by the vendor."
    row = rows[0]
    return f"Vendor sells it for {row.buy_price:,}c ({row.stock:,} in stock)."


def _vendor_details(item: ravenpy.Item, vendor: list[ravenpy.VendorStockItem]) -> str:
    """``?vendor``'s line: the plain copy's prices and stock and the players' market price.

    A number the vendor has no row for reads ``Unknown``, except the stock, which is 0, and the sell
    price, which falls back to the item table's.
    """
    rows = [x for x in vendor if x.item_id == item.id]
    plain = next((x for x in rows if x.enchantment is None), None)

    def coins(value: int | None) -> str:
        return "Unknown" if value is None else f"{value:,}c"

    sell = plain.sell_price if plain else item.sell_price
    text = (
        f"{item.name} – Sell price: {coins(sell)}"
        f" • Buy price: {coins(plain.buy_price if plain else None)}"
        f" • Stock: {plain.stock if plain else 0:,}"
        f" ✦ Market price: {coins(plain.market_price if plain else None)}"
    )
    if any(x.enchantment is not None for x in rows):
        text += " ✦ Enchanted versions are available"
    return text


def _market_text(item: ravenpy.Item, market) -> str:
    """The price range and total stock of the item's marketplace listings."""
    if isinstance(market, BaseException):
        logger.warning("Marketplace lookup failed: %r", market)
        return "Marketplace unavailable."
    listings = [x for x in market if x.item == item]
    if not listings:
        return "No marketplace listings."
    low = min(x.price_per_item for x in listings)
    high = max(x.price_per_item for x in listings)
    price = f"{low:,}c" if low == high else f"{low:,}c-{high:,}c"
    stock = sum(x.amount for x in listings)
    return f"Marketplace: {price} ({stock:,} in stock, {pl(len(listings), 'listing')})."


class HelperItemsCog(Cog):
    """Item lookups: gathering levels, details, requirements, uses and value."""

    default_dispatchers = Prefixes.HELPER

    help_doc = """
    Look up Ravenfall items, crafting recipes, recipe uses, vendor prices, and gathering level requirements.

    - **Item lookup:** `?item <name>` shows full details, `?req <name> [count]` shows crafting levels and scaled ingredients, `?uses <name>` lists recipes that use an item, `?value <name>` shows the vendor sell price, the vendor's buy price and stock, and the marketplace price range and stock, `?vendor <name>` shows the vendor's sell and buy prices, its stock and the market price from recent player sales, and `?search <text>` finds matching item names.
    - **Gathering tables:** `?wood`, `?fish`, `?crops`, `?forage`, and `?ores` list the skill levels required to gather each resource.
    - Item names use fuzzy matching, so partial names and minor typos usually work.
    """

    async def setup(self):
        self.refresh_items_task.start()

    async def stop(self):
        self.refresh_items_task.cancel()

    @routine(delta=timedelta(hours=2), wait_first=True, max_attempts=None)
    async def refresh_items_task(self):
        """Refetch RavenNest's item table every two hours, as the helper did."""
        await self.g_ctx.ravennest.refresh_items()
        clear_item_split_query()
        clear_item_list_cache()

    async def search_item(self, ctx: CommandEvent, query: str) -> ravenpy.Item | None:
        """The item a fuzzy name query means, or a reply saying why not."""
        return await search_item(ctx, query)

    def _item_from_args(self, args: tuple[str, ...]) -> tuple[str, int]:
        """Split ``<item name> [count]``, with a trailing number as the count."""
        if args and args[-1].isdigit():
            return " ".join(args[:-1]), int(args[-1])
        return " ".join(args), 1

    @command(aliases=["woodcuttingitems", "chop"])
    async def wood(self, ctx: CommandEvent):
        """List every log and the Woodcutting level required to chop it."""
        await ctx.message.send(
            f"🌳 Woodcutting level required to obtain logs: {get_wood()}", me=True
        )

    @command(aliases=["fishes", "fishingitems"])
    async def fish(self, ctx: CommandEvent):
        """List every fish and the Fishing level required to catch it."""
        await ctx.message.send(
            f"🎣 Fishing level required to obtain fish: {get_fish()}", me=True
        )

    @command(aliases=["crop", "farmingitems", "farm"])
    async def crops(self, ctx: CommandEvent):
        """List every crop and the Farming level required to grow it."""
        await ctx.message.send(
            f"🌾 Farming level required to obtain crops: {get_crops()}", me=True
        )

    @command(aliases=["foraging", "gatheringitems", "gather"])
    async def forage(self, ctx: CommandEvent):
        """List every forageable item and the Gathering level required to collect it."""
        await ctx.message.send(
            f"🧺 Gathering level required to obtain items: {get_forage()}", me=True
        )

    @command(aliases=["ore", "bar", "bars", "miningitems", "mine"])
    async def ores(self, ctx: CommandEvent):
        """List every ore and the Mining level required to mine it."""
        await ctx.message.send(
            f"⛏️ Mining level required to obtain ores: {get_ores()}", me=True
        )

    @command(aliases=["info"])
    @parameter("item_name", greedy=True)
    async def item(self, ctx: CommandEvent, item_name: str = ""):
        """Show an item's stats, status effects, requirements, drop source, recipe, and vendor value.

        Args:
            item_name: Item name to look up, or `rand`/`random` for a random item.
        """
        if item_name.strip().lower() in ('rand', 'random'):
            item = ravenpy.get_item(random.choice(ravenpy.get_all_item_names()))
        else:
            item = await self.search_item(ctx, item_name)
        if not item:
            return

        item_category = item.category.name
        name_desc = strjoin(
            " – ", item.name, item_category, strenclose("\"", "\"", " ", item.description),
        )

        stats_awdf = []
        for thing in item.stats:
            stats_awdf.append(f"{langstuff.stat_names[thing.stat]} {thing.level}")
        stats = ", ".join(stats_awdf)

        effects_asdf = []
        for thing in item.effects:
            stat_name = langstuff.status_effect_names_short[thing.effect]
            stat_duration = ""
            if thing.duration > 0:
                stat_duration = f"for {format_seconds(thing.duration, TimeSize.MEDIUM)}"
            stat_percent = ""
            if thing.percentage > 0:
                stat_percent = f"+{('%.1f' % (thing.percentage*100)).rstrip('0').rstrip('.')}%"
            stat_min = ""
            if thing.min_amount > 0:
                stat_min = f"(Min: {thing.min_amount})"
            effects_asdf.append(strjoin(' ', stat_name, stat_percent, stat_min, stat_duration))
        effects = ", ".join(effects_asdf)

        level_asdf = []
        level = ""
        if item.equip_requirements:
            for thing in item.equip_requirements:
                level_asdf.append(f"{thing.skill.name} {thing.level}")
            level = ", ".join(level_asdf) + " to equip"

        crafting_level = ""
        crafting = ""
        if item.craft_skill:
            crafting_level = f"{item.craft_skill.name} {item.craft_level} to create"
            ingredients = []
            for thing in item.craft_ingredients:
                ingredients.append(f"{thing.item.name} ×{thing.amount:,}")
            crafting = "Ingredients: " + ", ".join(ingredients)

        craft_fail_item = ""
        if item.craft_fail_item:
            craft_fail_item = f"May create {item.craft_fail_item.name} instead"

        drop_level = ""
        if item.drop_skill:
            drop_level = f"From {item.drop_skill.name} level {item.drop_level}"
        value = f"Sells for {pl(item.sell_price, 'coin')}"

        cooldown_time = ""
        if item.drop_cooldown:
            cooldown_time = f"Can be obtained every {format_seconds(item.drop_cooldown, TimeSize.MEDIUM)}"

        enchants = ""
        if item.enchantments:
            enchants = f"Up to {pl(item.enchantments, 'enchantment')}"

        item_level = ""
        if item.level > 0:
            item_level = f"Item level {item.level}"

        raid_drop = ""
        if item.raid_min_drop > 0:
            raid_drop = "Can drop in raids/dungeons"
            if item.raid_drop_month_length > 0:
                raid_drop += f" on {langstuff.month_names[item.raid_drop_month_start-1]}"
                if item.raid_drop_month_length > 1:
                    end_month = (item.raid_drop_month_start+item.raid_drop_month_length-1) % 12 + 1
                    raid_drop += f"-{langstuff.month_names[end_month]}"
            if item.drop_slayer_requirement > 1:
                raid_drop += f" with Slayer {item.drop_slayer_requirement}"

        soulbound = ""
        if item.soulbound:
            soulbound = "Cannot be gifted"

        if (len(crafting) + len(effects)) > 250:
            out_strs = strjoin_len(
                ' • ', MAX_MSG_LENGTH, name_desc, stats, effects, level, drop_level, item_level,
                enchants, raid_drop, soulbound, value
            )
            out_strs = strextend(out_strs, MAX_MSG_LENGTH, f" | Use {ctx.prefix}req to see crafting info")
        else:
            out_strs = strjoin_len(
                ' • ', MAX_MSG_LENGTH, name_desc, stats, effects, level, drop_level, item_level, cooldown_time,
                crafting_level, craft_fail_item, crafting, enchants, raid_drop, soulbound, value
            )
        for out_str in out_strs:
            await ctx.message.send(out_str, me=True)

    @command(aliases=["requirements", "craft", "reqs"])
    @parameter("item_name", greedy=True)
    async def req(self, ctx: CommandEvent, item_name: str = ""):
        """Show equip/drop levels and crafting ingredients for an item.

        Add a number at the end to multiply the ingredient amounts
        (e.g. `?req rune sword 5`).

        Args:
            item_name: Item name to look up, optionally followed by a quantity.
        """
        args = tuple(item_name.split())
        if not args:
            await ctx.message.send("Please include an item name.")
            return
        item_query_name, count = self._item_from_args(args)
        item = await self.search_item(ctx, item_query_name)
        if not item:
            return

        level_asdf = []
        level = ""
        if item.equip_requirements:
            for thing in item.equip_requirements:
                level_asdf.append(f"{thing.skill.name} {thing.level}")
            level = ", ".join(level_asdf) + " to equip"

        crafting_level = ""
        crafting = ""
        if item.craft_skill:
            crafting_level = f"{item.craft_skill.name} {item.craft_level} to create"
            ingredients = []
            for thing in item.craft_ingredients:
                ingredients.append(
                    f"{thing.amount*count:,}× {pl(thing.amount*count, thing.item.name, False)}"
                )

            crafting = f"To create {count:,}, you will need " + ", ".join(ingredients[:-1])
            if len(ingredients) > 1:
                crafting += f" and {ingredients[-1]}"
            else:
                crafting += ingredients[-1]
        else:
            crafting = "Uncraftable"

        craft_fail_item = ""
        if item.craft_fail_item:
            craft_fail_item = f"May create {item.craft_fail_item.name} instead"

        drop_level = ""
        if item.drop_skill:
            drop_level = f"From {item.drop_skill.name} level {item.drop_level}"

        value = f"Sells for {pl(item.sell_price, 'coin')}"

        raid_drop = ""
        if item.raid_min_drop > 0:
            raid_drop = "Can drop in raids/dungeons"
            if item.raid_drop_month_length > 0:
                raid_drop += f" on {langstuff.month_names[item.raid_drop_month_start-1]}"
                if item.raid_drop_month_length > 1:
                    end_month = (item.raid_drop_month_start+item.raid_drop_month_length-1) % 12 + 1
                    raid_drop += f"-{langstuff.month_names[end_month]}"
            if item.raid_drop_month_length > 1:
                raid_drop += f" with Slayer {item.drop_slayer_requirement}"

        cooldown_time = ""
        if item.drop_cooldown:
            cooldown_time = f"Can be obtained every {format_seconds(item.drop_cooldown, TimeSize.LONG)}"

        out_str = strjoin(
            ' • ', item.name, level, drop_level, cooldown_time, crafting_level,
            crafting, craft_fail_item, raid_drop, value
        )
        await ctx.message.send(out_str, me=True)

    @command(aliases=["usage", "use"])
    @parameter("item_name", greedy=True)
    async def uses(self, ctx: CommandEvent, item_name: str = ""):
        """List all crafting recipes that use an item as an ingredient.

        Args:
            item_name: Item name to look up.
        """
        item = await self.search_item(ctx, item_name)
        if not item:
            return

        if len(item.used_in) == 0:
            await ctx.message.send(f"{item.name} isn't used in any recipes.", me=True)
            return
        item_list = sorted([x.name for x in item.used_in])
        out_str = ', '.join(item_list[:-1])
        if len(item_list) > 1:
            out_str += f" and {item_list[-1]}"
        else:
            out_str += item_list[-1]
        await ctx.message.send(f"{item.name} is used in creating {out_str}", me=True)

    @command(aliases=["itemsearch", "find"])
    @parameter("item_name", greedy=True)
    async def search(self, ctx: CommandEvent, item_name: str = ""):
        """Search for items by partial name and list up to 25 close matches.

        Args:
            item_name: Text to match against item names.
        """
        item_name_full = item_name.strip()
        search_result = ravenpy.search_item(item_name_full, limit=25)
        results = ", ".join(
            item.name for item, score in search_result if score > MIN_SEARCH_THRESHOLD
        )
        if len(results) == 0:
            await ctx.message.send(f"No results for '{item_name_full}.'")
            return
        await ctx.message.send(f"Search results for '{item_name_full}': {results}")

    @command(aliases=["worth"])
    @parameter("item_name", greedy=True)
    async def value(self, ctx: CommandEvent, item_name: str = ""):
        """Show an item's vendor sell price, the vendor's current buy price and
        stock, and its marketplace price range and stock.

        Args:
            item_name: Item name to look up, or `rand`/`random` for a random item.
        """
        if item_name.strip().lower() in ('rand', 'random'):
            item = ravenpy.get_item(random.choice(ravenpy.get_all_item_names()))
        else:
            item = await self.search_item(ctx, item_name)
        if not item:
            return
        market, vendor = await asyncio.gather(
            self.g_ctx.ravennest.get_marketplace(),
            get_vendor_stock(self.g_ctx.ravennest),
            return_exceptions=True,
        )
        parts = [f"{item.name} can be vendored for {item.sell_price:,} coins."]
        parts.append(_vendor_text(item, vendor))
        parts.append(_market_text(item, market))
        await ctx.message.send(" ".join(p for p in parts if p), me=True)

    @command()
    @parameter("item_name", greedy=True)
    async def vendor(self, ctx: CommandEvent, item_name: str = ""):
        """Show the vendor's sell and buy prices and stock for an item, and its
        market price from recent player sales.

        Args:
            item_name: Item name to look up, or `rand`/`random` for a random item.
        """
        if not item_name.strip():
            await ctx.message.send("Usage: ?vendor <item name>", me=True)
            return
        if item_name.strip().lower() in ('rand', 'random'):
            item = ravenpy.get_item(random.choice(ravenpy.get_all_item_names()))
        else:
            item = await self.search_item(ctx, item_name)
        if not item:
            return
        try:
            vendor = await get_vendor_stock(self.g_ctx.ravennest)
        except Exception as e:
            logger.warning("Vendor lookup failed: %r", e)
            await ctx.message.send("Vendor unavailable.", me=True)
            return
        await ctx.message.send(_vendor_details(item, vendor), me=True)

    @command(aliases=["reloaditems", "refreshitems"])
    @checks(_OWNER_ONLY)
    async def fetchitems(self, ctx: CommandEvent):
        """Refresh the cached RavenNest item table."""
        await ctx.message.send("Fetching items...", me=True)
        await self.g_ctx.ravennest.refresh_items()
        clear_item_split_query()
        await publish_site_items()
        await ctx.message.send(
            f"Successfully refetched {len(ravenpy.get_all_items())} items", me=True
        )
