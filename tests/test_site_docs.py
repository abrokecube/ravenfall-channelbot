"""Tests for `!ask` documents on the site: the store, the renderer and the `/d/` routes."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from async_case import AsyncTestCase

from bot.ai_help.doc_store import (
    DOC_ID_RE,
    ChartSpecError,
    DocumentStore,
    PublishedDocument,
    PublishedWidget,
    parse_chart_spec,
)
from web.app import DOC_CSP, DocRenderCache, Site, SiteConfig
from web.doc_render import doc_page, render_document, render_markdown, render_widget
from web.push import PushStore

CHART = json.dumps({"type": "bar", "title": "Drops", "labels": ["a", "b"],
                    "datasets": [{"label": "</script><b>x", "data": [1, 2]}]})
WIDGET = PublishedWidget(id="calc", title="Exp calc", html="<p id=out>hi</p><script>out.textContent='ok'</script>",
                         height=240, libs=("chart",))


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DocumentStore(Path(self.tmp.name) / "docs")

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_and_load(self):
        doc = self.store.save("  A   title\nwith lines ", "# Hi", [WIDGET])
        self.assertRegex(doc.id, DOC_ID_RE)
        self.assertEqual(doc.title, "A title with lines")
        self.assertEqual(doc.revision, 1)
        loaded = self.store.load(doc.id)
        self.assertEqual(loaded, doc)
        self.assertEqual(loaded.widget("calc"), WIDGET)
        self.assertIsNone(self.store.load("../../etc/passwd"))
        self.assertIsNone(self.store.load("ffffffffffffffff"))

    def test_update_in_place_keeps_id_and_created_at(self):
        first = self.store.save("T", "one")
        second = self.store.save("T2", "two", doc_id=first.id)
        self.assertEqual(second.id, first.id)
        self.assertEqual(second.created_at, first.created_at)
        self.assertEqual(second.revision, 2)
        self.assertEqual(self.store.load(first.id).markdown, "two")
        other = self.store.save("T", "x", doc_id="not-an-id")
        self.assertNotEqual(other.id, first.id)
        self.assertEqual(len(list(self.store.directory.glob("*.json"))), 2)

    def test_file_has_no_private_ids(self):
        doc = self.store.save("T", "body")
        data = json.loads((self.store.directory / f"{doc.id}.json").read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"v", "id", "title", "markdown", "widgets", "created_at", "updated_at",
                                     "revision"})

    def test_duplicate_and_invalid_widgets_are_dropped(self):
        bad = PublishedWidget(id="Bad Id", title="", html="x")
        doc = self.store.save("T", "", [WIDGET, WIDGET, bad])
        self.assertEqual([w.id for w in doc.widgets], ["calc"])

    def test_cleanup(self):
        old = self.store.save("old", "x")
        new = self.store.save("new", "y")
        past = time.time() - 31 * 86400
        os.utime(self.store.directory / f"{old.id}.json", (past, past))
        tmp = self.store.directory / ".stray.tmp"
        tmp.write_text("x", encoding="utf-8")
        os.utime(tmp, (past, past))
        self.assertEqual(self.store.cleanup(30), 1)
        self.assertFalse(tmp.exists())
        self.assertIsNone(self.store.load(old.id))
        self.assertIsNotNone(self.store.load(new.id))
        self.assertEqual(self.store.cleanup(30, now=datetime.now(UTC) + timedelta(days=40)), 1)


class Charts(unittest.TestCase):
    def test_valid_spec_gets_defaults(self):
        spec = parse_chart_spec(CHART)
        self.assertEqual(spec["height"], 320)
        self.assertFalse(spec["stacked"])

    def test_invalid_specs(self):
        for source in ("not json", "[]", '{"type": "bubble", "labels": [], "datasets": []}',
                       '{"type": "bar", "labels": ["a"], "datasets": [{"data": [1]}], "onClick": 1}',
                       '{"type": "bar", "labels": ["a"], "datasets": [{"data": ["x"]}]}',
                       '{"type": "bar", "labels": ["a"], "datasets": [{"data": [1], "color": "red;x"}]}'):
            with self.assertRaises(ChartSpecError, msg=source):
                parse_chart_spec(source)


class Render(unittest.TestCase):
    def test_flags(self):
        r = render_markdown("# T\n\nplain")
        self.assertEqual(r.flags, frozenset())
        r = render_markdown("$x^2$\n\n```mermaid\ngraph TD\n  A --> B\n```\n\n```chart\n" + CHART + "\n```\n\n"
                            "```python\nx = 1\n```")
        self.assertTrue(r.has_math and r.has_mermaid and r.has_chart and r.has_code)
        self.assertFalse(r.has_widgets)

    def test_currency_is_not_math(self):
        r = render_markdown("It costs $5 or $10 to buy.")
        self.assertFalse(r.has_math)
        self.assertIn("$5 or $10", r.body)

    def test_gfm(self):
        body = render_markdown(
            "| a | b |\n| --- | --- |\n| 1 | 2 |\n\n- [x] done\n- [ ] todo\n\n~~old~~\n\n"
            "> [!WARNING]\n> careful\n\nSee https://example.com/x and a note[^1].\n\n[^1]: A note.\n\n"
            "::: details More\nhidden\n:::\n"
        ).body
        self.assertIn('<div class="table-wrap"><table>', body)
        self.assertIn("task-list-item-checkbox", body)
        self.assertIn("<s>old</s>", body)
        self.assertIn("markdown-alert-warning", body)
        self.assertIn('href="https://example.com/x"', body)
        self.assertIn('rel="nofollow noopener noreferrer"', body)
        self.assertIn("footnote", body)
        self.assertIn("<summary>More</summary>", body)

    def test_no_html_or_unsafe_links(self):
        body = render_markdown('<script>alert(1)</script>\n\n[x](javascript:alert(1)) ![i](https://e.com/a.png)').body
        self.assertNotIn("<script>", body)
        self.assertNotIn('href="javascript', body)
        self.assertNotIn("<img", body)
        self.assertIn('class="image-link"', body)

    def test_chart_json_is_escaped(self):
        body = render_markdown("```chart\n" + CHART + "\n```").body
        self.assertNotIn("</script><b>", body)
        self.assertIn("\\u003c/script\\u003e", body)

    def test_invalid_chart_shows_its_source(self):
        r = render_markdown('```chart\n{"type": "bubble"}\n```')
        self.assertFalse(r.has_chart)
        self.assertIn("Chart failed to render", r.body)
        self.assertIn("bubble", r.body)

    def test_widgets(self):
        other = PublishedWidget(id="tail", title="", html="<p>t</p>")
        doc = PublishedDocument(id="a" * 16, title="T", revision=3, widgets=(WIDGET, other),
                                markdown="Before\n\n::widget[calc]\n\n::widget[calc]\n\n::widget[nope]\n\nafter")
        r = render_document(doc)
        self.assertTrue(r.has_widgets)
        self.assertEqual(r.body.count("/w/calc?v=3"), 1)
        self.assertIn('sandbox="allow-scripts"', r.body)
        self.assertNotIn("allow-same-origin", r.body)
        self.assertIn("Missing widget: nope", r.body)
        self.assertLess(r.body.index("/w/calc"), r.body.index("after"))
        self.assertGreater(r.body.index("/w/tail"), r.body.index("after"), "unplaced widgets go at the end")
        self.assertNotIn("<p>t</p>", r.body, "widget html only goes in its frame")

    def test_page_links_only_what_it_uses(self):
        doc = PublishedDocument(id="b" * 16, title="<T>", markdown="plain", updated_at="2026-01-02T03:04:05+00:00")
        page = doc_page(doc, render_document(doc))
        self.assertIn("<title>&lt;T&gt;</title>", page)
        self.assertNotIn("katex", page)
        self.assertNotIn("mermaid", page)
        self.assertNotIn("chart.umd", page)
        self.assertIn("/static/doc.js", page)
        self.assertIn("2026-01-02 03:04 UTC", page)

    def test_widget_page(self):
        page = render_widget(WIDGET, static_origin="https://rf.example/")
        self.assertIn('src="https://rf.example/static/vendor/chart.umd.min.js"', page)
        self.assertNotIn("katex", page)
        self.assertIn("rf-widget-resize", page)
        self.assertIn(WIDGET.html, page)


class DocRoutes(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        docs = Path(self.tmp.name) / "documents"
        self.docs = DocumentStore(docs)
        self.site = Site(SiteConfig(self.tmp.name, 30, docs_dir=str(docs), doc_retention_days=30,
                                    public_url="https://rf.example"), PushStore())
        self.client = TestClient(TestServer(self.site.app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def test_document_page(self):
        doc = self.docs.save("Title", "# Hello\n\n::widget[calc]", [WIDGET])
        resp = await self.client.get(f"/d/{doc.id}")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["Content-Security-Policy"], DOC_CSP)
        self.assertIn("Hello", await resp.text())
        # Cloudflare's Browser Cache TTL rewrites `no-cache`, but not `no-store`.
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        etag = resp.headers["ETag"]
        again = await self.client.get(f"/d/{doc.id}", headers={"If-None-Match": etag})
        self.assertEqual(again.status, 304)
        __ = self.docs.save("Title", "# Changed", [WIDGET], doc_id=doc.id)
        changed = await self.client.get(f"/d/{doc.id}", headers={"If-None-Match": etag})
        self.assertEqual(changed.status, 200)
        self.assertIn("Changed", await changed.text())

    async def test_raw(self):
        doc = self.docs.save("T", "<b>raw</b> *md*")
        resp = await self.client.get(f"/d/{doc.id}/raw")
        self.assertEqual(resp.status, 200)
        self.assertTrue(resp.headers["Content-Type"].startswith("text/plain"))
        self.assertEqual(resp.headers["Content-Security-Policy"], "default-src 'none'; sandbox")
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.assertEqual(await resp.text(), "<b>raw</b> *md*")

    async def test_widget(self):
        doc = self.docs.save("T", "", [WIDGET])
        resp = await self.client.get(f"/d/{doc.id}/w/calc")
        self.assertEqual(resp.status, 200)
        csp = resp.headers["Content-Security-Policy"]
        self.assertIn("sandbox allow-scripts", csp)
        self.assertNotIn("allow-same-origin", csp)
        self.assertIn("https://rf.example/static/vendor/", csp)
        self.assertIn("connect-src 'none'", csp)
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertIn(WIDGET.html, await resp.text())
        for path in (f"/d/{doc.id}/w/nope", f"/d/{doc.id}/w/BAD", f"/d/{'f' * 16}/w/calc"):
            self.assertEqual((await self.client.get(path)).status, 404, path)

    async def test_not_found(self):
        for path in (f"/d/{'f' * 16}", "/d/short", "/d/" + "A" * 16, f"/d/{'f' * 16}/raw"):
            resp = await self.client.get(path)
            self.assertEqual(resp.status, 404, path)
        page = await (await self.client.get(f"/d/{'f' * 16}")).text()
        self.assertIn("expire 30 days", page)

    async def test_vendor_files(self):
        resp = await self.client.get("/static/vendor/katex/katex.min.css")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["Access-Control-Allow-Origin"], "*")
        self.site.limits.per_minute = 1
        statuses = [(await self.client.get("/static/vendor/chart.umd.min.js")).status for _ in range(3)]
        self.assertEqual(statuses, [200, 200, 200], "vendor files aren't rate limited")
        site_css = await self.client.get("/static/site.css")
        self.assertNotIn("Access-Control-Allow-Origin", site_css.headers)

    async def test_existing_routes_keep_their_csp(self):
        resp = await self.client.get("/")
        self.assertNotEqual(resp.headers.get("Content-Security-Policy"), DOC_CSP)

    async def test_without_documents(self):
        site = Site(SiteConfig(self.tmp.name, 30), PushStore())
        client = TestClient(TestServer(site.app()))
        await client.start_server()
        try:
            doc = self.docs.save("T", "x")
            self.assertEqual((await client.get(f"/d/{doc.id}")).status, 404)
        finally:
            await client.close()


class RenderCacheTests(unittest.TestCase):
    def test_lru_and_stamp(self):
        cache = DocRenderCache(size=2)
        doc = PublishedDocument(id="a" * 16, title="", markdown="")
        from web.app import DocRender
        for key in ("a", "b", "c"):
            cache.put(key, DocRender(stamp=(1, 1), doc=doc, page="", etag="e"))
        self.assertEqual(len(cache), 2)
        self.assertIsNone(cache.get("a", (1, 1)))
        self.assertIsNotNone(cache.get("b", (1, 1)))
        self.assertIsNone(cache.get("b", (2, 1)))


if __name__ == "__main__":
    unittest.main()
