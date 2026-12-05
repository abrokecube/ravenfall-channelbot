"""Run with: python -m unittest tests.test_helper_market

The ported ravenhelper-bot marketplace commands: `?market <item>` (with
`inspect`), and the paged listing list with its newest/oldest/cheapest/
expensive sorts.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

import ravenpy

from bot.cogs.helper.market import HelperMarketCog
from tests.helper_case import FakeCharacter, FakeListing, HelperCogCase


def make_listing(
    item_name: str,
    *,
    seller: str = "char-1",
    amount: int = 1,
    price: int = 1000,
    age: timedelta = timedelta(minutes=5),
) -> FakeListing:
    return FakeListing(
        ravenpy.get_item(item_name),
        seller_char_id=seller,
        amount=amount,
        price_per_item=price,
        created=datetime.now(timezone.utc) - age,
    )


class HelperMarketTests(HelperCogCase):
    cog_classes = (HelperMarketCog,)

    async def test_item_listings_are_cheapest_first(self):
        self.rf.market = (
            make_listing("Rune Sword", amount=1, price=2000),
            make_listing("Rune Sword", amount=4, price=1500),
        )
        out = await self.dispatch_joined("?market rune sword")
        self.assertIn("2 listings of Rune Sword found:", out)
        first = out.index("1,500c")
        second = out.index("2,000c")
        self.assertLess(first, second)
        self.assertIn("(4,", out)
        self.assertNotIn(" by ", out)

    async def test_item_listings_inspect_shows_sellers(self):
        self.rf.characters = {
            "char-1": FakeCharacter("char-1", "alice", "12345678"),
        }
        self.rf.market = (make_listing("Rune Sword"),)
        out = await self.dispatch_joined("?market inspect rune sword")
        self.assertIn("by alice:", out)

    async def test_item_not_listed(self):
        self.rf.market = ()
        out = await self.dispatch_joined("?market rune sword")
        self.assertEqual(out, "/me Rune Sword was not found in the marketplace.")

    async def test_missing_name_and_aliases(self):
        self.assertEqual(
            await self.dispatch_joined("?market"),
            "Please include an item name.",
        )
        self.rf.market = (make_listing("Rune Sword"),)
        marketplace = await self.dispatch("?marketplace rune sword")
        buy = await self.dispatch("?buy rune sword")
        self.assertEqual(marketplace, buy)
        self.assertIn("1 listing of Rune Sword found:", marketplace[0])

    async def test_list_newest_and_pages(self):
        now = datetime.now(timezone.utc)
        listings = [
            FakeListing(
                ravenpy.get_item("Bronze Axe"),
                amount=1,
                price_per_item=100 * (i + 1),
                created=now - timedelta(minutes=i),
            )
            for i in range(7)
        ]
        self.rf.market = tuple(listings)
        first = await self.dispatch_joined("?market list")
        self.assertIn("Newest listings ✦ Page 1/2 ✦", first)
        self.assertIn("100c", first)
        self.assertNotIn("700c", first)

        second = await self.dispatch_joined("?market list 2")
        self.assertIn("Page 2/2", second)
        self.assertIn("700c", second)
        self.assertIn("600c", second)

    async def test_list_sorts(self):
        self.rf.market = (
            make_listing("Bronze Axe", price=100, age=timedelta(minutes=1)),
            make_listing("Iron Axe", price=300, age=timedelta(minutes=10)),
            make_listing("Steel Axe", price=200, age=timedelta(minutes=5)),
        )
        charged = {
            "?market cheapest": "Cheapest listings",
            "?market expensive": "Most expensive listings",
            "?market oldest": "Oldest listings",
            "?market newest": "Newest listings",
            "?marketplace cheapest": "Cheapest listings",
            "?buy cheapest": "Cheapest listings",
        }
        for invocation, title in charged.items():
            out = await self.dispatch_joined(invocation)
            self.assertIn(f"{title} ✦ Page 1/1", invocation + ": " + out)

        expensive = await self.dispatch_joined("?market expensive")
        self.assertLess(expensive.index("300c"), expensive.index("200c"))

        cheapest = await self.dispatch_joined("?market price")
        self.assertLess(cheapest.index("100c"), cheapest.index("200c"))

        oldest = await self.dispatch_joined("?market old")
        self.assertLess(oldest.index("300c"), oldest.index("100c"))

    async def test_list_falls_back_to_the_group_when_sort_is_unknown(self):
        # `?market` alone is the item fallback, not a listing list, so the
        # listing sort is only reached through the "list"/sort names.
        self.rf.market = (make_listing("Rune Sword"),)
        out = await self.dispatch_joined("?market price_reverse")
        self.assertIn("Most expensive listings", out)

    async def test_list_page_bounds(self):
        self.rf.market = (make_listing("Rune Sword"),)
        low = await self.dispatch_joined("?market list 0")
        self.assertEqual(low, "uuh Page number starts at 1")
        high = await self.dispatch_joined("?market list 5")
        self.assertEqual(high, "uuh There are only 1 pages")
        junk = await self.dispatch_joined("?market list soon")
        self.assertEqual(junk, "uuh soon is not a page number")

    async def test_list_inspect(self):
        self.rf.characters = {
            "char-1": FakeCharacter("char-1", "alice", "12345678"),
        }
        self.rf.market = (make_listing("Rune Sword"),)
        out = await self.dispatch_joined("?market list inspect")
        self.assertIn("by alice:", out)
        self.assertIn("1,000c", out)

    async def test_list_shows_amount_when_more_than_one(self):
        self.rf.market = (make_listing("Rune Sword", amount=3),)
        out = await self.dispatch_joined("?market list")
        self.assertIn("3 available,", out)

    async def test_commands_do_not_answer_on_bang(self):
        self.assertEqual(await self.dispatch("!market rune sword"), [])
        self.assertEqual(await self.dispatch("!market list"), [])


if __name__ == "__main__":
    unittest.main()
