"""Tests for the item reference: the bot's `items.json` (`bot/itemref.py`) and the site's `/items` pages."""

from __future__ import annotations

import gzip
import json
import re
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from async_case import AsyncTestCase
from live_socket import until, ws_messages

from bot.itemref import (
    GROUPS,
    build_item_reference,
    item_entry,
    item_slug,
    load_item_prices,
    load_item_reference,
    save_item_reference,
)
from ravenpy import ravenpy
from web.app import Limits, Site, SiteConfig
from web.items import ItemReference, items_page
from web.push import PushStore

_REFERENCE: dict | None = None


def reference() -> dict:
    """The reference built from ravenpy's bundled items and the repo's prices (built once)."""
    global _REFERENCE
    if _REFERENCE is None:
        _REFERENCE = build_item_reference(ravenpy.get_all_items(), load_item_prices("data/item_values.json"))
    return _REFERENCE


def entry(name: str) -> dict:
    data = reference()
    for o in data["I"]:
        if o["n"] == name:
            return o
    raise KeyError(name)


class Build(unittest.TestCase):
    def test_every_item_once_with_unique_slugs(self):
        data = reference()
        self.assertEqual(len(data["I"]), len(ravenpy.get_all_items()))
        slugs = [o["u"] for o in data["I"]]
        self.assertEqual(len(slugs), len(set(slugs)))
        self.assertEqual(data["C"], list(GROUPS))
        self.assertTrue(all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", s) for s in slugs))

    def test_weapon_entry(self):
        o = entry("Abraxas 2H Axe")
        data = reference()
        self.assertEqual(data["C"][o["c"]], "Weapons")
        self.assertEqual(data["T"][o["t"]], "TwoHandedAxe")
        self.assertEqual(data["M"][o["m"]], "Abraxas")
        self.assertEqual(o["u"], "abraxas-2h-axe")
        self.assertEqual(o["rq"], ["Attack", 120])
        self.assertEqual(o["gs"], "MELEE_POWER:112;MELEE_ACCURACY:89;POISON_DAMAGE:25%")
        self.assertEqual(o["cr"], ["Crafting", 163, [["Abraxas Bar", 5]]])
        self.assertGreater(o["p"], 0)
        self.assertNotIn("sb", o)

    def test_materials_food_and_soulbound(self):
        data = reference()
        ore = entry("Abraxas Ore")
        self.assertEqual(data["C"][ore["c"]], "Raw Materials")
        self.assertEqual(ore["dr"][:2], ["Mining", 350])
        self.assertIn("Abraxas Bar", ore["ui"])
        bar = entry("Abraxas Bar")
        self.assertEqual(data["C"][bar["c"]], "Materials")
        self.assertGreater(len(bar["ui"]), 10)  # the whole list, not cut short
        self.assertEqual(bar["ui"], sorted(bar["ui"]))
        fish = entry("Anglerfish")
        self.assertEqual(data["C"][fish["c"]], "Food")
        # An instant effect has 0 seconds, never a negative duration.
        self.assertEqual(fish["ef"][0][:2], ["Heal", 0])
        staff = entry("Batwing Staff")
        self.assertEqual(staff["sb"], 1)
        self.assertEqual(staff["p"], 0)

    def test_burned_food_and_makes(self):
        by_name = {i.name: i for i in ravenpy.get_all_items()}
        chicken = item_entry(by_name["Roasted Chicken"], 1, "x")
        self.assertEqual(chicken["fl"], ["Burned Chicken", 0.2, 1, 0])
        # What can't fail says nothing, and neither does what only comes from failing.
        self.assertNotIn("fl", entry("Abraxas Bar"))
        self.assertNotIn("fl", entry("Burned Chicken"))
        self.assertNotIn("cr", entry("Burned Chicken"))
        # RavenNest's public recipes leave out how many one try makes.
        self.assertEqual(entry("Golden Leaf")["mk"], 10)
        self.assertEqual(entry("Raw Chicken Leg")["mk"], 2)
        self.assertEqual(sum("mk" in o for o in reference()["I"]), 2)

    def test_beastmaster_gear_needs_taming(self):
        self.assertEqual(entry("Primal Hide Vest")["rq"], ["Taming", 650])
        self.assertEqual(entry("Fledgling Pelt Hood")["rq"], ["Taming", 1])
        self.assertEqual(entry("Nightfall Hood")["rq"], ["Attack", 900])

    def test_armor_outside_the_metals_is_class_gear_by_eights(self):
        # The page's tiers view (items.js `LINES`) reads a set and tier from the material number.
        data = reference()
        armor = [o for o in data["I"] if data["C"][o["c"]] == "Armor" and o.get("mv", 0) > 28]
        lines: dict[int, set[int]] = {}
        for o in armor:
            lines.setdefault((o["mv"] - 29) // 8, set()).add(o["mv"])
            self.assertTrue(o["n"].startswith(data["M"][o["m"]] + " "), o["n"])
        script = (Path("web/static/items.js")).read_text(encoding="utf-8")
        names = re.findall(r'"([^"]+)"', script.split("const LINES = [", 1)[1].split("]", 1)[0])
        self.assertEqual(sorted(lines), list(range(len(names))))
        self.assertTrue(all(len(tiers) == 8 for tiers in lines.values()))

    def test_items_ravennest_has_as_plain_resources_have_groups(self):
        data = reference()
        for name, group in {
            "Ruby": "Gems", "Amethyst": "Gems", "Flawless Ruby": "Gems", "Chipped Shadowstone": "Gems",
            "Diamond Raven Pet": "Pets", "Ruby Ring": "Accessories",
            "Boar Egg": "Pet Eggs", "Bud Seed": "Pet Eggs", "Eggs": "Raw Materials",
            "Galleon": "Boats", "Keel": "Materials", "Wood Plank": "Materials",
            "Cabbage": "Raw Materials", "Banana": "Raw Materials",
            "Admirals Spyglass": "Keepsakes", "Old Boot": "Oddities", "Message in a Bottle": "Oddities",
            "Iron Nugget": "Other",
        }.items():
            self.assertEqual(data["C"][entry(name)["c"]], group, name)

    def test_few_items_are_left_in_other(self):
        # Many more means the game has a new kind of item, which needs a group.
        data = reference()
        other = [o["n"] for o in data["I"] if data["C"][o["c"]] == "Other"]
        self.assertLess(len(other), 25, other)

    def test_the_page_has_every_group_as_a_tab(self):
        script = Path("web/static/items.js").read_text(encoding="utf-8")
        tabs = re.findall(r'"([^"]+)"', script.split("const CATS = [", 1)[1].split("]", 1)[0])
        self.assertEqual(tabs, ["All", *GROUPS])

    def test_slug(self):
        self.assertEqual(item_slug("Abraxas 2H Axe"), "abraxas-2h-axe")
        self.assertEqual(item_slug("Rune's  Edge!"), "rune-s-edge")
        self.assertEqual(item_slug("!!"), "item")


class FileRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "docs" / "items.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_skips_unchanged_and_keeps_no_temp_files(self):
        content = {"v": 1, "C": list(GROUPS), "T": [], "M": [], "I": [{"n": "A", "u": "a", "c": 0, "lv": 1, "p": 3}]}
        self.assertTrue(save_item_reference(self.path, content))
        saved = load_item_reference(self.path)
        self.assertIn("updated_at", saved)
        self.assertFalse(save_item_reference(self.path, json.loads(json.dumps(content))))
        content["I"][0]["p"] = 4
        self.assertTrue(save_item_reference(self.path, content))
        self.assertEqual(load_item_reference(self.path)["I"][0]["p"], 4)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["items.json"])

    def test_bad_files(self):
        self.assertIsNone(load_item_reference(self.path))
        self.path.parent.mkdir(parents=True)
        self.path.write_text("nope", encoding="utf-8")
        with self.assertLogs("bot.itemref", "WARNING"):
            self.assertIsNone(load_item_reference(self.path))
        self.path.write_text(json.dumps({"v": 99, "I": []}), encoding="utf-8")
        self.assertIsNone(load_item_reference(self.path))

    def test_prices(self):
        p = Path(self.tmp.name) / "values.json"
        p.write_text(json.dumps({"Abraxas Bar": 199, "Junk": "x"}), encoding="utf-8")
        self.assertEqual(load_item_prices(p), {"abraxas bar": 199})
        with self.assertLogs("bot.itemref", "WARNING"):
            self.assertEqual(load_item_prices(Path(self.tmp.name) / "missing.json"), {})


class Page(unittest.TestCase):
    def test_page_has_no_inline_styles_and_escapes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "items.json"
        content = {"v": 1, "C": list(GROUPS), "T": [], "M": [],
                   "I": [{"n": "Bad <b>", "u": "bad-b", "c": 10, "lv": 1, "p": 0, "d": "</script><x>"}]}
        save_item_reference(path, content)
        loaded = ItemReference(path).load()
        page = items_page(loaded, towns=["borkedcube"], slug="bad-b")
        self.assertNotRegex(page, r"\sstyle=")
        self.assertNotIn("<b>", page.split("<main", 1)[1].split("</main>", 1)[0])
        self.assertIn("Bad &lt;b&gt; · Item reference", page)
        self.assertNotIn("</script><x>", page)
        cfg = json.loads(re.search(r'id="it-data">(.*?)</script>', page, re.S).group(1))
        self.assertEqual(cfg["item"], "bad-b")
        self.assertEqual(cfg["towns"], ["borkedcube"])
        self.assertTrue(cfg["data"].startswith("/items/data.json?v="))

        # The item's window is open, with its name and description, before any script runs.
        # Not a <dialog>: an open one swallows Firefox for Android's back gesture.
        self.assertNotIn("<dialog", page)
        window = re.search(r'<div class="it-dialog" ([^>]*)>(.*?)<div class="it-backdrop"', page, re.S)
        self.assertNotRegex(window.group(1), r"\bhidden\b")
        self.assertIn("Bad &lt;b&gt;</h2>", window.group(2))
        self.assertIn("&lt;/script&gt;&lt;x&gt;", window.group(2))
        self.assertIn('<a class="close" id="close" href="/items"', window.group(2))
        # The list alone has it closed and empty.
        window = re.search(r'<div class="it-dialog" ([^>]*)>(.*?)<div class="it-backdrop"', items_page(loaded), re.S)
        self.assertRegex(window.group(1), r"\bhidden$")
        self.assertIn('<h2 id="item-name"></h2>', window.group(2))


class Routes(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "items.json"
        self.site = Site(SiteConfig(self.tmp.name, 30, items_path=str(self.path)), PushStore())
        self.client = TestClient(TestServer(self.site.app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def test_missing_file(self):
        resp = await self.client.get("/items")
        self.assertEqual(resp.status, 503)
        resp = await self.client.get("/items/data.json")
        self.assertEqual(resp.status, 503)

    async def test_pages_and_data(self):
        save_item_reference(self.path, reference())
        resp = await self.client.get("/items")
        self.assertEqual(resp.status, 200)
        page = await resp.text()
        self.assertIn("/static/items.js", page)
        self.assertNotIn("mockup", page.lower())
        data_url = json.loads(re.search(r'id="it-data">(.*?)</script>', page, re.S).group(1))["data"]
        etag = resp.headers["ETag"]
        resp = await self.client.get("/items", headers={"If-None-Match": etag})
        self.assertEqual(resp.status, 304)

        resp = await self.client.get("/items/abraxas-2h-axe")
        self.assertEqual(resp.status, 200)
        self.assertIn('<h2 id="item-name">Abraxas 2H Axe</h2>', await resp.text())
        for bad in ("/items/no-such-item", "/items/Abraxas", "/items/a..b"):
            resp = await self.client.get(bad)
            self.assertEqual(resp.status, 404, bad)

        resp = await self.client.get(data_url, headers={"Accept-Encoding": "gzip"}, auto_decompress=False)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["Content-Encoding"], "gzip")
        self.assertIn("immutable", resp.headers["Cache-Control"])
        raw = await resp.read()
        self.assertEqual(json.loads(gzip.decompress(raw))["I"][0]["n"], reference()["I"][0]["n"])
        resp = await self.client.get("/items/data.json?v=old", headers={"Accept-Encoding": "identity"})
        self.assertEqual(resp.headers["Cache-Control"], "no-cache")
        self.assertNotIn("Content-Encoding", resp.headers)
        self.assertEqual(len((await resp.json())["I"]), len(reference()["I"]))

    async def test_home_links_items(self):
        resp = await self.client.get("/")
        self.assertIn('href="/items"', await resp.text())


if __name__ == "__main__":
    unittest.main()


class StockSocket(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "items.json"
        self.store = PushStore()
        self.demand: list[tuple[str, set]] = []
        self.site = Site(SiteConfig(self.tmp.name, 30, items_path=str(self.path)), self.store,
                         set_demand=lambda topic, keys: self.demand.append((topic, set(keys))))
        self.client = TestClient(TestServer(self.site.app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def test_stock_demand_and_updates(self):
        self.store.synced()
        self.store.put("stock", "abc", {"town": "abc", "items": {"Coal": 3}, "coins": 10, "at": time.time() - 5})
        ws = await self.client.ws_connect("/items/events")
        first = await ws_messages(ws, count=1)
        self.assertEqual(first[0][0], "stock")
        self.assertEqual(first[0][1]["items"], {"Coal": 3})
        self.assertGreaterEqual(first[0][1]["age"], 4)
        self.assertNotIn("partial", first[0][1])
        self.assertEqual(self.demand[-1], ("stock", {"all"}))
        self.store.put(
            "stock", "def", {"town": "def", "items": {"Logs": 1}, "coins": None, "at": time.time(), "partial": True})
        nxt = await ws_messages(ws, count=1)
        self.assertEqual((nxt[0][1]["town"], nxt[0][1]["partial"]), ("def", True))
        # The bot goes away: nothing is sent, and the last counts are kept for new viewers.
        self.store.disconnected()
        self.assertEqual(self.site.stock.stock("abc")["items"], {"Coal": 3})
        await ws.close()
        await until(lambda: not self.site.stock.viewers)
        self.assertEqual(self.demand[-1], ("stock", set()))

    async def test_page_points_at_socket(self):
        save_item_reference(self.path, {"v": 1, "C": list(GROUPS), "T": [], "M": [],
                                        "I": [{"n": "A", "u": "a", "c": 0, "lv": 1, "p": 1}]})
        page = await (await self.client.get("/items")).text()
        cfg = json.loads(re.search(r'id="it-data">(.*?)</script>', page, re.S).group(1))
        self.assertEqual(cfg["events"], "/items/events")

    async def test_not_a_websocket(self):
        resp = await self.client.get("/items/events")
        self.assertEqual(resp.status, 426)


class LookupSocket(AsyncTestCase):
    """`/items/events` answers `lookup` messages with the bot's reply as `viewer`."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "items.json"
        save_item_reference(self.path, {"v": 1, "C": list(GROUPS), "T": [], "M": [],
                                        "I": [{"n": "A", "u": "a", "c": 0, "lv": 1, "p": 1}]})
        self.calls: list[tuple[str, str | None]] = []
        self.reply: dict | None = {"chars": [{"i": 1, "name": "Main"}]}

        async def lookup(login, key=None):
            self.calls.append((login, key))
            return self.reply

        self.site = Site(SiteConfig(self.tmp.name, 30, items_path=str(self.path)), PushStore(), lookup=lookup)
        self.client = TestClient(TestServer(self.site.app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def ask(self, ws, login, k=None):
        await ws.send_json({"type": "lookup", "login": login, **({"k": k} if k else {})})
        return (await ws_messages(ws, until="viewer"))[-1][1]

    async def test_page_turns_lookups_on(self):
        page = await (await self.client.get("/items")).text()
        cfg = json.loads(re.search(r'id="it-data">(.*?)</script>', page, re.S).group(1))
        self.assertTrue(cfg["lookup"])

    async def test_lookup_and_key(self):
        ws = await self.client.ws_connect("/items/events")
        viewer = await self.ask(ws, "@SomeOne", "q7m2xk4d")
        self.assertEqual(viewer, {"login": "someone", "chars": [{"i": 1, "name": "Main"}]})
        self.assertEqual(self.calls, [("someone", "q7m2xk4d")])
        # A malformed key isn't passed on.
        for bad in ("<script>", "1a2b.0123456789abcdef01234567"):
            await self.ask(ws, "someone", bad)
            self.assertEqual(self.calls[-1], ("someone", None))
        await ws.close()

    async def test_bad_login_never_reaches_the_bot(self):
        ws = await self.client.ws_connect("/items/events")
        viewer = await self.ask(ws, "not a login")
        self.assertIn("error", viewer)
        self.assertEqual(self.calls, [])
        await ws.close()

    async def test_no_bot_answer(self):
        self.reply = None
        ws = await self.client.ws_connect("/items/events")
        viewer = await self.ask(ws, "someone")
        self.assertEqual(viewer["login"], "someone")
        self.assertIn("error", viewer)
        await ws.close()

    async def test_rate_limited_per_ip(self):
        self.site.lookup_limits = Limits(per_minute=2)
        ws = await self.client.ws_connect("/items/events")
        for _ in range(2):
            self.assertNotIn("error", await self.ask(ws, "someone"))
        self.assertIn("error", await self.ask(ws, "someone"))
        self.assertEqual(len(self.calls), 2)
        await ws.close()

    async def test_without_lookup_the_page_says_so(self):
        site = Site(SiteConfig(self.tmp.name, 30, items_path=str(self.path)), PushStore())
        client = TestClient(TestServer(site.app()))
        await client.start_server()
        try:
            page = await (await client.get("/items")).text()
            cfg = json.loads(re.search(r'id="it-data">(.*?)</script>', page, re.S).group(1))
            self.assertFalse(cfg["lookup"])
        finally:
            await client.close()
