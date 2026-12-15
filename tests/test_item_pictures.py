"""Tests for the `/items` pictures: `bot/itempictures.py`, against a fake GitHub."""

from __future__ import annotations

import io
import json
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from async_case import AsyncTestCase

from bot.clients.session import close_session
from bot.itempictures import (
    PICTURE_FILE_RE,
    ItemPictures,
    git_hash,
    load_picture_ids,
    picture_id,
    pictures_dir,
)
from bot.itemref import build_item_reference, publish_item_reference
from ravenpy import ravenpy
from web.app import Limits, Site, SiteConfig
from web.push import PushStore


def png(color: str, size: tuple[int, int] = (300, 100)) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, "PNG")
    return out.getvalue()


def item(name: str, id_: str = "0-0") -> SimpleNamespace:
    return SimpleNamespace(name=name, id=id_)


class Sync(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name) / "item-images"
        self.files = {"steel-helmet.png": png("red"), "admirals-hat.png": png("blue"), "ab-12.png": png("green"),
                      "unused.png": png("white")}
        self.served: dict[str, bytes] = {}  # what a download gives, where it's not the listed file
        self.status = 200
        self.asked: Counter[str] = Counter()
        app = web.Application()
        app.router.add_get("/list", self._list)
        app.router.add_get("/raw/{name}", self._raw)
        self.server = TestServer(app)
        await self.server.start_server()
        self.pictures = self.make()

    async def asyncTearDown(self):
        await close_session()
        await self.server.close()
        self.tmp.cleanup()

    def make(self) -> ItemPictures:
        return ItemPictures(self.folder, list_url=str(self.server.make_url("/list")),
                            file_url=str(self.server.make_url("/raw")), delay=0)

    async def _list(self, _request: web.Request) -> web.Response:
        self.asked["list"] += 1
        tree = [{"path": n, "type": "blob", "sha": git_hash(d), "size": len(d)} for n, d in self.files.items()]
        return web.json_response({"tree": [*tree, {"path": "old", "type": "tree", "sha": "0" * 40}]})

    async def _raw(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        self.asked[name] += 1
        if self.status != 200:
            return web.Response(status=self.status)
        return web.Response(body=self.served.get(name) or self.files[name])

    async def test_downloads_shrinks_and_names_by_hash(self):
        items = [item("Steel Helmet"), item("Admiral's Hat"), item("Other Name", "ab-12"), item("No Picture")]
        self.assertEqual(await self.pictures.sync(items), 3)
        ids = load_picture_ids(self.folder)
        self.assertEqual(set(ids), {"steel-helmet.png", "admirals-hat.png", "ab-12.png"})
        self.assertEqual(ids["steel-helmet.png"], git_hash(self.files["steel-helmet.png"])[:10])
        self.assertEqual([picture_id(i, ids) for i in items], [*(ids[n] for n in
                         ("steel-helmet.png", "admirals-hat.png", "ab-12.png")), None])
        for size in (80, 256):
            path = self.folder / f"{ids['steel-helmet.png']}-{size}.webp"
            self.assertTrue(PICTURE_FILE_RE.match(path.name))
            with Image.open(path) as picture:
                self.assertEqual(picture.format, "WEBP")
                self.assertEqual(picture.width, size)  # the whole picture, not cropped
                self.assertAlmostEqual(picture.height, size / 3, delta=1)

    async def test_only_new_and_changed_are_downloaded(self):
        items = [item("Steel Helmet"), item("Admiral's Hat")]
        await self.pictures.sync(items)
        self.assertEqual(await self.pictures.sync(items), 0)
        self.assertEqual(self.asked, {"list": 1, "steel-helmet.png": 1, "admirals-hat.png": 1})
        # After a restart: listed again, and only the changed one is asked for.
        old = load_picture_ids(self.folder)["steel-helmet.png"]
        self.files["steel-helmet.png"] = png("yellow")
        self.assertEqual(await self.make().sync(items), 1)
        self.assertEqual(self.asked, {"list": 2, "steel-helmet.png": 2, "admirals-hat.png": 1})
        new = load_picture_ids(self.folder)["steel-helmet.png"]
        self.assertNotEqual(new, old)
        self.assertTrue((self.folder / f"{old}-80.webp").exists())  # for pages still open
        # A picture whose file is gone comes back.
        (self.folder / f"{new}-256.webp").unlink()
        self.assertEqual(await self.make().sync(items), 1)

    async def test_stale_copy_is_left_for_later(self):
        self.served["steel-helmet.png"] = png("black")
        self.assertEqual(await self.pictures.sync([item("Steel Helmet")]), 0)
        self.assertEqual(load_picture_ids(self.folder), {})
        self.served.clear()
        self.assertEqual(await self.pictures.sync([item("Steel Helmet")]), 1)

    async def test_bad_picture_is_skipped_and_not_asked_for_again(self):
        self.files["admirals-hat.png"] = b"not a picture"
        items = [item("Steel Helmet"), item("Admiral's Hat")]
        with self.assertLogs("bot.itempictures", "WARNING"):
            self.assertEqual(await self.pictures.sync(items), 1)
        await self.pictures.sync(items)
        self.assertEqual(self.asked["admirals-hat.png"], 1)
        self.assertEqual(set(load_picture_ids(self.folder)), {"steel-helmet.png"})

    async def test_refusal_raises_and_keeps_what_is_there(self):
        await self.pictures.sync([item("Steel Helmet")])
        self.status = 429
        with self.assertRaises(aiohttp.ClientError):
            await self.pictures.sync([item("Steel Helmet"), item("Admiral's Hat")])
        self.assertEqual(set(load_picture_ids(self.folder)), {"steel-helmet.png"})


class Served(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.items_path = Path(self.tmp.name) / "items.json"
        self.folder = pictures_dir(self.items_path)
        self.folder.mkdir()
        site = Site(SiteConfig(self.tmp.name, 30, items_path=str(self.items_path)), PushStore(),
                    limits=Limits(per_minute=3))
        self.client = TestClient(TestServer(site.app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def test_served_for_good_and_past_the_request_limit(self):
        (self.folder / "0123456789-80.webp").write_bytes(b"picture")
        for _ in range(6):
            resp = await self.client.get("/items/img/0123456789-80.webp")
            self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.read(), b"picture")
        self.assertEqual(resp.headers["Content-Type"], "image/webp")
        self.assertIn("immutable", resp.headers["Cache-Control"])
        self.assertIn("img-src 'self'", resp.headers["Content-Security-Policy"])
        self.assertEqual((await self.client.get("/items/no-such-item")).status, 503)  # still counted: the first of 3

    async def test_nothing_else_in_the_folder_is_served(self):
        (self.folder / "index.json").write_text("{}")
        for name in ("index.json", "..%2Fitems.json", "0123456789-99.webp", "0123456789-80.webp", "x"):
            resp = await self.client.get(f"/items/img/{name}")
            self.assertEqual(resp.status, 404, name)
            self.assertNotIn("immutable", resp.headers["Cache-Control"])

    def test_ids_in_the_item_file(self):
        first = ravenpy.get_all_items()[0]
        name = first.name.lower().replace("'", "").replace(" ", "-") + ".png"
        (self.folder / "index.json").write_text(json.dumps({name: "0123456789"}))
        self.assertTrue(publish_item_reference(str(self.items_path), "data/item_values.json"))
        entries = json.loads(self.items_path.read_text(encoding="utf-8"))["I"]
        self.assertEqual({o["n"]: o["im"] for o in entries if "im" in o}, {first.name: "0123456789"})
        self.assertFalse(any("im" in o for o in build_item_reference([first], {})["I"]))


if __name__ == "__main__":
    import unittest
    unittest.main()
