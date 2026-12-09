"""Run with: python -m unittest tests.test_helper_items

The ported ravenhelper-bot item commands: gathering lists, `?item`, `?req`,
`?uses`, `?search`, `?value` and the owner-only `?fetchitems`.
"""

from __future__ import annotations

import unittest
from unittest import mock

import ravenpy

from bot.cogs.helper import items as helper_items
from bot.cogs.helper.items import HelperItemsCog
from tests.helper_case import FakeListing, HelperCogCase
from tests.test_channel_bugfixes import set_env


class HelperItemsTests(HelperCogCase):
    cog_classes = (HelperItemsCog,)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        helper_items.clear_item_list_cache()
        self.addCleanup(helper_items.clear_item_list_cache)
        helper_items.clear_vendor_cache()
        self.addCleanup(helper_items.clear_vendor_cache)

    async def test_gathering_lists(self):
        wood = await self.dispatch_joined("?wood")
        self.assertTrue(wood.startswith("/me 🌳 Woodcutting level required to obtain logs:"))
        self.assertIn("Bristle - 10", wood)
        self.assertNotIn("Bristle Logs", wood)

        fish = await self.dispatch_joined("?fish")
        self.assertIn("🎣 Fishing level required to obtain fish:", fish)
        self.assertIn("Sprat - 1", fish)
        self.assertNotIn("Raw Sprat", fish)

        crops = await self.dispatch_joined("?crops")
        self.assertIn("🌾 Farming level required to obtain crops:", crops)

        forage = await self.dispatch_joined("?forage")
        self.assertIn("🧺 Gathering level required to obtain items:", forage)

        ores = await self.dispatch_joined("?ores")
        self.assertIn("⛏️ Mining level required to obtain ores:", ores)
        self.assertIn("Copper - 1", ores)
        self.assertNotIn("Copper Ore", ores)

    async def test_gathering_aliases(self):
        self.assertEqual(await self.dispatch("?chop"), await self.dispatch("?wood"))
        self.assertEqual(await self.dispatch("?fishes"), await self.dispatch("?fish"))
        self.assertEqual(await self.dispatch("?farm"), await self.dispatch("?crops"))
        self.assertEqual(await self.dispatch("?gather"), await self.dispatch("?forage"))
        self.assertEqual(await self.dispatch("?mine"), await self.dispatch("?ores"))

    async def test_gathering_lists_are_cached(self):
        first = helper_items.get_wood()
        self.assertIs(helper_items.get_wood(), first)
        helper_items.clear_item_list_cache()
        self.assertEqual(helper_items.get_wood(), first)

    async def test_item_shows_stats_requirements_and_value(self):
        out = await self.dispatch("?item rune sword")
        self.assertGreaterEqual(len(out), 1)
        joined = " ".join(out)
        self.assertIn("Rune Sword – Weapon", joined)
        self.assertIn("Weapon aim 50", joined)
        self.assertIn("Attack 70 to equip", joined)
        self.assertIn("Crafting 95 to create", joined)
        self.assertIn("Ingredients: Rune Bar ×3", joined)
        self.assertIn("Sells for 1,653 coins", joined)

    async def test_item_alias_info_and_missing_name(self):
        self.assertEqual(
            await self.dispatch("?info rune sword"),
            await self.dispatch("?item rune sword"),
        )
        empty = await self.dispatch_joined("?item")
        self.assertIn("Please include an item name.", empty)

    async def test_item_unknown_name_suggests_matches(self):
        out = await self.dispatch_joined("?item rune swrod")
        # 90 is over the 80 point threshold, so it resolves rather than suggests.
        self.assertIn("Rune Sword", out)

        out = await self.dispatch_joined("?item xxxxxxxxxxxxxxxxxxxxxx")
        self.assertIn("Couldn't find 'xxxxxxxxxxxxxxxxxxxxxx', did you mean", out)

    async def test_item_unknown_name_without_close_matches(self):
        out = await self.dispatch_joined(
            "?item zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"
        )
        self.assertEqual(
            out, "No results for 'zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz'"
        )

    async def test_item_random(self):
        out = await self.dispatch("?item random")
        self.assertGreaterEqual(len(out), 1)
        self.assertTrue(out[0].startswith("/me "))

    async def test_req_lists_ingredients_for_a_count(self):
        out = await self.dispatch_joined("?req rune sword 5")
        self.assertIn("Crafting 95 to create", out)
        self.assertIn("To create 5, you will need 15× Rune Bars", out)
        self.assertIn("Sells for 1,653 coins", out)

    async def test_req_uncraftable_and_missing_name(self):
        out = await self.dispatch_joined("?req abraxas ore")
        self.assertIn("Uncraftable", out)
        self.assertIn("From Mining level 350", out)

        empty = await self.dispatch_joined("?req")
        self.assertIn("Please include an item name.", empty)

    async def test_uses_says_when_nothing_uses_the_item(self):
        out = await self.dispatch_joined("?uses rune sword")
        self.assertIn("Rune Sword isn't used in any recipes.", out)

    async def test_uses_lists_recipes(self):
        out = await self.dispatch_joined("?uses rune bar")
        self.assertIn("Rune Bar is used in creating", out)
        self.assertIn(" and ", out)

    async def test_search(self):
        out = await self.dispatch_joined("?search rune sword")
        self.assertIn("Search results for 'rune sword':", out)
        self.assertIn("Rune Sword", out)

        none = await self.dispatch_joined(
            "?find zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"
        )
        self.assertIn(
            "No results for 'zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz.'", none
        )

    @staticmethod
    def vendor_row(item, *, stock, buy_price, enchantment=None):
        return ravenpy.VendorStockItem(
            item_id=item.id,
            name=item.name,
            type="OneHandedSword",
            category="Weapon",
            enchantment=enchantment,
            stock=stock,
            buy_price=buy_price,
            sell_price=item.sell_price,
            market_price=None,
            market_sales=0,
            item=item,
        )

    async def test_value(self):
        sword = ravenpy.get_item("Rune Sword")
        self.rf.market = (
            FakeListing(sword, price_per_item=2500, amount=3),
            FakeListing(sword, price_per_item=1200, amount=10),
            FakeListing(ravenpy.get_item("Rune Axe"), price_per_item=1),
        )
        self.rf.vendor = [
            self.vendor_row(ravenpy.get_item("Rune Axe"), stock=5, buy_price=1),
            self.vendor_row(sword, stock=7, buy_price=9999, enchantment="Power+5%"),
            self.vendor_row(sword, stock=1234, buy_price=3306),
        ]
        out = await self.dispatch_joined("?value rune sword")
        self.assertEqual(
            out,
            "/me Rune Sword can be vendored for 1,653 coins. "
            "Vendor sells it for 3,306c (1,234 in stock). "
            "Marketplace: 1,200c-2,500c (13 in stock, 2 listings).",
        )
        self.assertEqual(await self.dispatch_joined("?worth rune sword"), out)
        # The second lookup within a minute reuses the vendor stock.
        self.assertEqual(self.rf.vendor_requests, 1)

    async def test_value_without_vendor_or_listings(self):
        out = await self.dispatch_joined("?value rune sword")
        self.assertEqual(
            out,
            "/me Rune Sword can be vendored for 1,653 coins. "
            "Not sold by the vendor. No marketplace listings.",
        )

    async def test_value_when_lookups_fail(self):
        self.rf.get_vendor_stock = mock.AsyncMock(side_effect=ConnectionError("api down"))
        self.rf.get_marketplace = mock.AsyncMock(side_effect=ConnectionError("api down"))
        with self.assertLogs("bot.cogs.helper.items", "WARNING"):
            out = await self.dispatch_joined("?value rune sword")
        self.assertEqual(
            out,
            "/me Rune Sword can be vendored for 1,653 coins. "
            "Vendor price unavailable. Marketplace unavailable.",
        )

    @staticmethod
    def with_market(row, price, sales):
        row.market_price = price
        row.market_sales = sales
        return row

    async def test_vendor(self):
        sword = ravenpy.get_item("Rune Sword")
        self.rf.vendor = [
            self.vendor_row(ravenpy.get_item("Rune Axe"), stock=5, buy_price=1),
            self.with_market(self.vendor_row(sword, stock=479, buy_price=4959), 4200, 3),
        ]
        out = await self.dispatch_joined("?vendor rune sword")
        self.assertEqual(
            out,
            "/me Rune Sword – Sell price: 1,653c • Buy price: 4,959c • Stock: 479 "
            "✦ Market price: 4,200c",
        )

    async def test_vendor_with_enchanted_versions_and_no_market_price(self):
        sword = ravenpy.get_item("Rune Sword")
        self.rf.vendor = [
            self.vendor_row(sword, stock=7, buy_price=9999, enchantment="Power+5%"),
            self.vendor_row(sword, stock=0, buy_price=4959),
        ]
        out = await self.dispatch_joined("?vendor rune sword")
        self.assertEqual(
            out,
            "/me Rune Sword – Sell price: 1,653c • Buy price: 4,959c • Stock: 0 "
            "✦ Market price: Unknown ✦ Enchanted versions are available",
        )

    async def test_vendor_without_the_item(self):
        out = await self.dispatch_joined("?vendor rune sword")
        self.assertEqual(
            out,
            "/me Rune Sword – Sell price: 1,653c • Buy price: Unknown • Stock: 0 "
            "✦ Market price: Unknown",
        )

    async def test_vendor_with_only_enchanted_copies(self):
        sword = ravenpy.get_item("Rune Sword")
        self.rf.vendor = [
            self.vendor_row(sword, stock=7, buy_price=9999, enchantment="Power+5%"),
        ]
        out = await self.dispatch_joined("?vendor rune sword")
        self.assertEqual(
            out,
            "/me Rune Sword – Sell price: 1,653c • Buy price: Unknown • Stock: 0 "
            "✦ Market price: Unknown ✦ Enchanted versions are available",
        )

    async def test_vendor_when_the_lookup_fails(self):
        self.rf.get_vendor_stock = mock.AsyncMock(side_effect=ConnectionError("api down"))
        with self.assertLogs("bot.cogs.helper.items", "WARNING"):
            out = await self.dispatch_joined("?vendor rune sword")
        self.assertEqual(out, "/me Vendor unavailable.")

    async def test_vendor_without_an_item_shows_usage(self):
        self.assertEqual(
            await self.dispatch_joined("?vendor"), "/me Usage: ?vendor <item name>"
        )
        self.assertEqual(self.rf.vendor_requests, 0)

    async def test_fetchitems_is_owner_only(self):
        set_env(self, OWNER_TWITCH_ID="4242")
        refused = await self.dispatch("?fetchitems", user="viewer", user_id="1001")
        self.assertEqual(len(refused), 1)
        self.assertIn("Check failed", refused[0])
        self.assertEqual(self.rf.refresh_count, 0)

    async def test_fetchitems_refetches_for_the_owner(self):
        set_env(self, OWNER_TWITCH_ID="4242")
        replies = await self.dispatch("?fetchitems", user="owner", user_id="4242")
        self.assertEqual(replies[0], "/me Fetching items...")
        self.assertEqual(self.rf.refresh_count, 1)
        self.assertIn("Successfully refetched", replies[-1])
        self.assertIn(" items", replies[-1])

    async def test_commands_do_not_answer_on_bang(self):
        self.assertEqual(await self.dispatch("!wood"), [])
        self.assertEqual(await self.dispatch("!item rune sword"), [])


class nullcontext:
    """A stand-in for ``contextlib.nullcontext`` used by the caching test."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


if __name__ == "__main__":
    unittest.main()
