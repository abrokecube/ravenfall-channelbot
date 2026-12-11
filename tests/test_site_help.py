"""Tests for the bot's command list on the site: `help.json` and the `/help` routes."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from async_case import AsyncTestCase

from bot.helppage import SCHEMA_VERSION, HelpCategory, HelpCommand, HelpPage, anchor_id, load_help, save_help
from web.app import DOC_CSP, Site, SiteConfig
from web.help_render import help_page
from web.push import PushStore


def sample_page(summary: str = "Shows stock.") -> HelpPage:
    return HelpPage(
        prefixes=("!", "?"),
        categories=(
            HelpCategory(id="cat-help", name="Help", guide="**Prefixes:** `!` and `?`", commands=(
                HelpCommand(id="help", name="help", display="!help/?help", summary="Show help.",
                            markdown="### `!help/?help (command_name: Text)`\n\nShow help."),
            )),
            HelpCategory(id="cat-credits", name="Credits", commands=(
                HelpCommand(id="stock", name="stock", display="!stock", aliases=("s",), summary=summary,
                            markdown=f"### `!stock (item)`\n\n{summary} <script>alert(1)</script>"),
                HelpCommand(id="givecredits", name="givecredits", display="!givecredits",
                            markdown="### `!givecredits <user>`", restricted=True, limited_to=("moderator",)),
            )),
            HelpCategory(id="cat-admin", name="Admin", commands=(
                HelpCommand(id="restart", name="restart", display="!restart", markdown="### `!restart`",
                            restricted=True, limited_to=("administrator",)),
            )),
        ),
        updated_at="2026-12-10T12:00:00+00:00",
    )


class HelpFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "docs" / "help.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip_and_unchanged_skip(self):
        page = sample_page()
        self.assertTrue(save_help(self.path, page))
        self.assertEqual(load_help(self.path), page)
        # Only the time differs: not rewritten.
        later = HelpPage(prefixes=page.prefixes, categories=page.categories, updated_at="2027-01-01T00:00:00+00:00")
        self.assertFalse(save_help(self.path, later))
        self.assertTrue(save_help(self.path, sample_page("Shows the stock.")))
        self.assertEqual(load_help(self.path).command("stock").summary, "Shows the stock.")
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["help.json"])

    def test_bad_files(self):
        self.assertIsNone(load_help(self.path))
        self.path.parent.mkdir(parents=True)
        self.path.write_text("not json", encoding="utf-8")
        with self.assertLogs("bot.helppage", "WARNING"):
            self.assertIsNone(load_help(self.path))
        self.path.write_text(json.dumps({"v": SCHEMA_VERSION + 1, "categories": []}), encoding="utf-8")
        self.assertIsNone(load_help(self.path))

    def test_anchor_id(self):
        self.assertEqual(anchor_id("Credits, Stock & Scrolls"), "credits-stock-scrolls")
        self.assertEqual(anchor_id("rf_reauth"), "rf_reauth")
        self.assertEqual(anchor_id("!!"), "x")


class Render(unittest.TestCase):
    def test_public_page_leaves_out_restricted(self):
        page = help_page(sample_page(), show_all=False)
        self.assertIn('id="stock"', page)
        self.assertNotIn("givecredits", page)
        # A category with only restricted commands disappears.
        self.assertNotIn("cat-admin", page)
        self.assertIn('href="/help/all"', page)
        self.assertIn("Show all (2 restricted)", page)
        self.assertIn('<details class="help-guide" open><summary>Guide: Help</summary>', page)
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertIn('data-search="!stock stock s shows stock."', page)
        self.assertIn("Updated 2026-12-10 12:00 UTC.", page)

    def test_sidebar_lists_the_shown_commands(self):
        page = help_page(sample_page(), show_all=False)
        side = page[page.index('<aside class="help-side"'):page.index("</aside>")]
        self.assertIn('id="help-filter"', side)
        self.assertIn('<li data-cmd="stock"><a href="#stock">!stock</a></li>', side)
        self.assertIn('<a href="#cat-credits">Credits</a> <span class="side-n">1</span>', side)
        self.assertNotIn("givecredits", side)
        self.assertIn('id="side-toggle"', page)
        self.assertLess(page.index("</aside>"), page.index('<main class="markdown-content doc help"'))
        side_all = help_page(sample_page(), show_all=True)
        self.assertIn('<li data-cmd="givecredits"><a href="#givecredits" class="restricted"', side_all)
        self.assertIn('<span class="side-n">2</span>', side_all)

    def test_all_page_badges_restricted(self):
        page = help_page(sample_page(), show_all=True)
        self.assertIn('id="givecredits"', page)
        self.assertIn('<span class="help-badge" title="Restricted command">moderator</span>', page)
        self.assertIn('id="cat-admin"', page)
        self.assertIn('href="/help" class="button">[public only]</a>', page)
        self.assertIn('class="restricted"', page)


class HelpRoutes(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "documents" / "help.json"
        self.site = Site(SiteConfig(self.tmp.name, 30, help_path=str(self.path)), PushStore())
        self.client = TestClient(TestServer(self.site.app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def test_missing_list(self):
        resp = await self.client.get("/help")
        self.assertEqual(resp.status, 503)
        self.assertIn("Command list unavailable", await resp.text())

    async def test_pages_cache_and_update(self):
        save_help(self.path, sample_page())
        resp = await self.client.get("/help")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["Content-Security-Policy"], DOC_CSP)
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        text = await resp.text()
        self.assertIn('id="stock"', text)
        self.assertNotIn("givecredits", text)
        etag = resp.headers["ETag"]

        resp = await self.client.get("/help", headers={"If-None-Match": etag})
        self.assertEqual(resp.status, 304)

        resp = await self.client.get("/help/all")
        self.assertIn('id="givecredits"', await resp.text())
        self.assertNotEqual(resp.headers["ETag"], etag)

        save_help(self.path, sample_page("Lists the vendor stock."))
        # Make sure the stamp moves even on a coarse clock.
        st = os.stat(self.path)
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        resp = await self.client.get("/help", headers={"If-None-Match": etag})
        self.assertEqual(resp.status, 200)
        self.assertIn("Lists the vendor stock.", await resp.text())

    async def test_static_files_and_home_link(self):
        for name in ("help.css", "help.js"):
            resp = await self.client.get(f"/static/{name}")
            self.assertEqual(resp.status, 200, name)
        resp = await self.client.get("/")
        self.assertIn('href="/help"', await resp.text())

    async def test_without_help_path(self):
        site = Site(SiteConfig(self.tmp.name, 30), PushStore())
        client = TestClient(TestServer(site.app()))
        await client.start_server()
        try:
            resp = await client.get("/help/all")
            self.assertEqual(resp.status, 503)
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
