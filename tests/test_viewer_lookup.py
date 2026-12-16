"""`/items` viewer lookups: the signed key, each character's entry, the cache, and the push channel round trip."""

from __future__ import annotations

import asyncio
import time
import unittest

from async_case import AsyncTestCase
from ravenpy import ravenpy

from bot import sitepush
from bot.sitepush import SitePublisher
from bot.viewerlookup import (
    KEY_PERIOD_S,
    ViewerLookup,
    character_entry,
    check_viewer_key,
    key_secret,
    sign_viewer_key,
    wear_slot,
)
from tests.test_helper_characters import make_char
from web.push import PushListener, PushStore

SECRET = key_secret("token")


def _item_id(name: str) -> str:
    return ravenpy._items_name_data[name].id


class ViewerKey(unittest.TestCase):
    def test_round_trip(self):
        key = sign_viewer_key(SECRET, "Someone", now=1000)
        self.assertTrue(check_viewer_key(SECRET, "someone", key, now=1000 + 3600))

    def test_other_login_or_secret(self):
        key = sign_viewer_key(SECRET, "someone", now=1000)
        self.assertFalse(check_viewer_key(SECRET, "someone2", key, now=1000))
        self.assertFalse(check_viewer_key(key_secret("other"), "someone", key, now=1000))

    def test_short_and_fit_for_a_link(self):
        self.assertRegex(sign_viewer_key(SECRET, "someone"), r"^[a-z2-7]{8}$")

    def test_good_for_24_to_30_hours(self):
        hour = 3600
        start = 1000 * KEY_PERIOD_S
        for made, good_for in ((start, 30 * hour), (start + KEY_PERIOD_S - 1, 24 * hour + 1)):
            key = sign_viewer_key(SECRET, "someone", now=made)
            self.assertTrue(check_viewer_key(SECRET, "someone", key, now=made))
            self.assertTrue(check_viewer_key(SECRET, "someone", key, now=made + good_for - 1))
            self.assertFalse(check_viewer_key(SECRET, "someone", key, now=made + good_for))

    def test_junk(self):
        key = sign_viewer_key(SECRET, "someone", now=1000)
        for junk in (None, "", "abc", "zz.zz", key + "a", key[:-1], key.upper() + "!", "\u00e9" * 8):
            self.assertFalse(check_viewer_key(SECRET, "someone", junk, now=1000))


class Entry(unittest.TestCase):
    def test_character_entry(self):
        sword = next(i for i in ravenpy.get_all_items() if i.type is not None and i.type.name == "TwoHandedSword")
        items = [
            {"itemId": _item_id("Iron Ore"), "amount": 12},
            {"itemId": _item_id("Iron Ore"), "amount": 3},
            {"itemId": _item_id("Copper Ore"), "amount": 0},
            {"itemId": sword.id, "amount": 1, "equipped": True},
        ]
        char = make_char(name="Main", index=1, items=items, skills={"attack": (100, 55)})
        entry = character_entry(char)
        self.assertEqual(entry["i"], 2)
        self.assertEqual(entry["name"], "Main")
        self.assertEqual(entry["lv"]["Attack"], 55)
        self.assertEqual(entry["inv"], {"iron ore": 15})
        self.assertEqual(entry["worn"], {"melee": sword.name.lower()})
        self.assertIsNone(entry["town"])

    def test_wear_slots(self):
        by_type = {}
        for item in ravenpy.get_all_items():
            if item.type is not None:
                by_type.setdefault(item.type.name, item)
        expect = {"TwoHandedBow": "bow", "TwoHandedStaff": "staff", "Helmet": "Helmet", "OneHandedSword": "melee",
                  "TwoHandedAxe": "melee", "Ring": "Ring"}
        for kind, slot in expect.items():
            if kind in by_type:
                self.assertEqual(wear_slot(by_type[kind]), slot, kind)

    def test_worn_hood_is_in_the_helmet_slot(self):
        items = [{"itemId": _item_id(n), "amount": 1, "equipped": True} for n in ("Prowler Hood", "Prowler Tunic")]
        entry = character_entry(make_char(name="Main", index=0, items=items))
        self.assertEqual(entry["worn"], {"Helmet": "prowler hood", "Chest": "prowler tunic"})

    def test_class_headgear_is_worn_as_a_helmet_and_looks_are_not_worn(self):
        for name in ("Nightfall Hood", "Nightfall Mask", "Starcaller Wizard Hat", "Archon Armet"):
            self.assertEqual(wear_slot(ravenpy.get_item(name)), "Helmet", name)
        looks = [i for i in ravenpy.get_all_items() if i.category and i.category.name in ("Cosmetic", "Skin")]
        self.assertTrue(looks)
        self.assertEqual({wear_slot(i) for i in looks}, {None})


class Lookup(AsyncTestCase):
    def setUp(self):
        self.now = 0.0
        self.fetches: list[str] = []
        self.users = {"someone": ("10", [make_char(name="Main", index=0), make_char(name="Alt", index=1)])}
        self.credits = {"10": 1234}

        async def fetch(login):
            self.fetches.append(login)
            await asyncio.sleep(0)
            return self.users.get(login)

        async def read_credits(twitch_id):
            return self.credits[twitch_id]

        self.lookup = ViewerLookup(fetch, read_credits, SECRET, ttl=60, clock=lambda: self.now)

    async def test_characters_without_credits(self):
        reply = await self.lookup("@SomeOne")
        self.assertEqual(reply["login"], "someone")
        self.assertEqual([c["name"] for c in reply["chars"]], ["Main", "Alt"])
        self.assertNotIn("credits", reply)

    async def test_credits_with_a_good_key(self):
        reply = await self.lookup("someone", sign_viewer_key(SECRET, "someone"))
        self.assertEqual(reply["credits"], 1234)
        bad = await self.lookup("someone", sign_viewer_key(SECRET, "other"))
        self.assertNotIn("credits", bad)

    async def test_cached_for_a_minute_and_shared(self):
        await asyncio.gather(self.lookup("someone"), self.lookup("someone"))
        await self.lookup("someone")
        self.assertEqual(self.fetches, ["someone"])
        self.now = 61
        await self.lookup("someone")
        self.assertEqual(self.fetches, ["someone", "someone"])

    async def test_unknown_user_and_bad_login(self):
        self.assertIn("error", await self.lookup("nobody"))
        self.assertIn("error", await self.lookup("no spaces!"))
        self.assertEqual(self.fetches, ["nobody"])

    async def test_failure_is_an_error_reply_and_not_cached(self):
        async def broken(_login):
            raise RuntimeError("down")

        self.lookup.fetch = broken
        with self.assertLogs("bot.viewerlookup", "WARNING"):
            self.assertIn("error", await self.lookup("someone"))
        self.lookup.fetch = lambda login: asyncio.sleep(0, self.users.get(login))
        self.assertIn("chars", await self.lookup("someone"))


async def _until(predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.02)


class PushRoundTrip(AsyncTestCase):
    async def asyncSetUp(self):
        self.store = PushStore()
        self.listener = PushListener(self.store, "secret", 0)
        await self.listener.start()
        self.pub = SitePublisher("127.0.0.1", self.listener.port, "secret", min_backoff=0.05, max_backoff=0.1)

    async def asyncTearDown(self):
        await self.pub.stop()
        await self.listener.stop()

    async def test_lookup_reaches_the_bot_and_back(self):
        seen = []

        async def handler(login, key):
            seen.append((login, key))
            return {"login": login, "chars": []}

        self.pub.lookup_handler = handler
        self.assertIsNone(await self.listener.lookup("someone"))  # No bot yet
        self.pub.start()
        await _until(lambda: self.listener.can_look_up)
        reply = await self.listener.lookup("someone", "abc")
        self.assertEqual(reply, {"login": "someone", "chars": []})
        self.assertEqual(seen, [("someone", "abc")])

    async def test_process_handler_and_none(self):
        sitepush.set_publisher(self.pub)
        self.addCleanup(sitepush.set_publisher, None)
        self.pub.start()
        await _until(lambda: self.listener.can_look_up)
        reply = await self.listener.lookup("someone")
        self.assertIn("error", reply)

        async def handler(login, key):
            return {"login": login, "chars": [1]}

        sitepush.set_lookup_handler(handler)
        self.addCleanup(sitepush.set_lookup_handler, None)
        self.assertEqual((await self.listener.lookup("someone"))["chars"], [1])

    async def test_a_lost_bot_ends_the_wait(self):
        started = asyncio.Event()

        async def handler(login, key):
            started.set()
            await asyncio.sleep(30)
            return {}

        self.pub.lookup_handler = handler
        self.pub.start()
        await _until(lambda: self.listener.can_look_up)
        waiting = asyncio.create_task(self.listener.lookup("someone", timeout=10))
        await asyncio.wait_for(started.wait(), 5)
        await self.pub.stop()
        self.assertIsNone(await asyncio.wait_for(waiting, 5))

    async def test_an_old_bot_gets_no_lookups(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.listener.port)
        writer.write(b'{"type":"auth","token":"secret","v":2}\n{"type":"synced"}\n')
        await writer.drain()
        await _until(lambda: self.store.live)
        self.assertFalse(self.listener.can_look_up)
        self.assertIsNone(await self.listener.lookup("someone", timeout=0.2))
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(reader.readline(), 0.3)
        writer.close()

    async def test_timeout(self):
        async def handler(login, key):
            await asyncio.sleep(30)
            return {}

        self.pub.lookup_handler = handler
        self.pub.start()
        await _until(lambda: self.listener.can_look_up)
        self.assertIsNone(await self.listener.lookup("someone", timeout=0.2))


if __name__ == "__main__":
    unittest.main()
