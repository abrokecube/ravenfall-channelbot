"""Tests for the stock feed: each town's stock for the site's `/items` (`bot/stockfeed.py`)."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from async_case import AsyncTestCase

from bot.stockfeed import DEMAND_KEY, TOPIC, StockFeed, fetch_stock
from fake_multichat import multichat_source
from ravenpy import ravenpy


def item_id(name: str) -> str:
    return ravenpy._items_name_data[name].id


class Counting(AsyncTestCase):
    async def test_counts_skip_equipped_unknown_and_empty(self):
        users = [
            {"items": [{"id": item_id("Abraxas Bar"), "amount": 5, "equipped": False},
                       {"id": item_id("Abraxas Bar"), "amount": 1, "equipped": True},
                       {"id": "no-such-id", "amount": 3, "equipped": False},
                       {"id": item_id("Coal"), "amount": 0, "equipped": False}]},
            {"items": [{"id": item_id("Abraxas Bar"), "amount": 2, "equipped": False}]},
            {"items": None},
        ]
        self.assertEqual((await multichat_source(items=users).town_items("1")).item_counts, {"Abraxas Bar": 7})

    async def test_coins(self):
        users = [{"coins": 5}, {"coins": -3}, {"coins": None}, {"coins": 10}]
        self.assertEqual((await multichat_source(coins=users).town_coins("1")).coins, 15)


class Fetch(AsyncTestCase):
    async def test_payload_and_failures(self):
        channel = SimpleNamespace(channel_id="1", channel_name="BorkedCube", manager=SimpleNamespace())
        items = [{"items": [{"id": item_id("Coal"), "amount": 4, "equipped": False}]}]
        coins = [{"coins": 9}]
        channel.manager.helper_source = multichat_source(items=items, coins=coins)
        payload = await fetch_stock(channel)
        self.assertEqual(payload["town"], "borkedcube")
        self.assertEqual(payload["items"], {"Coal": 4})
        self.assertEqual(payload["coins"], 9)
        channel.manager.helper_source = multichat_source(items=items)
        self.assertIsNone((await fetch_stock(channel))["coins"])
        channel.manager.helper_source = multichat_source(coins=coins)
        with self.assertLogs("bot.stockfeed", "INFO"):
            self.assertIsNone(await fetch_stock(channel))


class Feed(AsyncTestCase):
    def make(self, **kw):
        self.now = 1000.0
        self.demand: set[str] = set()
        self.published: list[tuple[str, str, dict]] = []
        self.fetched: list[str] = []
        towns = [SimpleNamespace(channel_id=str(i), channel_name=n) for i, n in enumerate(["Abc", "Def"])]

        async def fetch(channel):
            self.fetched.append(channel.channel_name)
            if channel.channel_name == "Def" and kw.get("def_fails"):
                return None
            return {"town": channel.channel_name.lower(), "items": {}, "coins": 1}

        feed = StockFeed(SimpleNamespace(channels=towns), publish=lambda t, k, p: self.published.append((t, k, p)) or True,
                         demand=lambda: self.demand, enabled=lambda: True, fetch=fetch,
                         subscribe_demand=lambda listener: (lambda: None), interval=45, grace=60,
                         clock=lambda: self.now)
        return feed

    async def settle(self, feed):
        if feed._poll is not None:
            await feed._poll

    async def test_polls_only_while_demanded(self):
        feed = self.make(def_fails=True)
        feed.tick()
        await self.settle(feed)
        self.assertEqual(self.fetched, [])
        self.demand = {DEMAND_KEY}
        feed.tick()
        await self.settle(feed)
        self.assertEqual(sorted(self.fetched), ["Abc", "Def"])
        # A town that fails isn't published (the site keeps its last counts).
        self.assertEqual([(t, k) for t, k, _ in self.published], [(TOPIC, "abc")])
        self.now += 10
        feed.tick()
        await self.settle(feed)
        self.assertEqual(len(self.fetched), 2)  # not due yet
        self.now += 40
        feed.tick()
        await self.settle(feed)
        self.assertEqual(len(self.fetched), 4)
        # The viewer leaves: polling goes on through the grace period, then stops.
        self.demand = set()
        self.now += 50
        feed.tick()
        await self.settle(feed)
        self.assertEqual(len(self.fetched), 6)
        self.now += 61
        feed.tick()
        await self.settle(feed)
        self.assertFalse(feed.watched)
        self.now += 100
        feed.tick()
        await self.settle(feed)
        self.assertEqual(len(self.fetched), 6)

    async def test_start_stop(self):
        feed = self.make()
        feed.tick_s = 0.01
        self.demand = {DEMAND_KEY}
        feed.start()
        for _ in range(100):
            if self.published:
                break
            await asyncio.sleep(0.01)
        await feed.stop()
        self.assertTrue(self.published)


if __name__ == "__main__":
    unittest.main()
