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

from bot.ai_help.doc_markdown import ANCHOR_RE, document_sections, heading_anchors, section_anchors
from bot.ai_help.doc_store import (
    DOC_ID_RE,
    ChartSpecError,
    DocumentStore,
    PublishedDocument,
    PublishedWidget,
    parse_chart_spec,
)
from web.app import DOC_CSP, DocRenderCache, Site, SiteConfig
from web.doc_render import diff_lines, doc_page, render_document, render_markdown, render_widget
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

    def test_cleanup_keeps_documents_and_removes_stale_temp_files(self):
        old = self.store.save("old", "x")
        new = self.store.save("new", "y")
        past = time.time() - 400 * 86400
        os.utime(self.store.directory / f"{old.id}.json", (past, past))
        tmp = self.store.directory / ".stray.tmp"
        tmp.write_text("x", encoding="utf-8")
        os.utime(tmp, (past, past))
        fresh_tmp = self.store.directory / ".fresh.tmp"
        fresh_tmp.write_text("x", encoding="utf-8")
        self.assertEqual(self.store.cleanup(), 1)
        self.assertFalse(tmp.exists())
        self.assertTrue(fresh_tmp.exists())
        self.assertIsNotNone(self.store.load(old.id))
        self.assertIsNotNone(self.store.load(new.id))
        self.assertEqual(self.store.cleanup(now=datetime.now(UTC) + timedelta(days=4000)), 1)
        self.assertIsNotNone(self.store.load(old.id))
        self.assertIsNotNone(self.store.load(new.id))


class Revisions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DocumentStore(Path(self.tmp.name) / "docs")

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_earlier_revision_is_kept(self):
        first = self.store.save("T", "one", [WIDGET])
        for text in ("two", "three", "four"):
            __ = self.store.save("T", text, doc_id=first.id)
        self.assertEqual(self.store.revisions(first.id), [1, 2, 3])
        old = self.store.load_revision(first.id, 1)
        self.assertEqual((old.markdown, old.revision, old.widgets), ("one", 1, (WIDGET,)))
        self.assertEqual(self.store.load_revision(first.id, 3).markdown, "three")
        self.assertEqual(self.store.load(first.id).markdown, "four")
        for bad in (0, 4, -1, True):
            self.assertIsNone(self.store.load_revision(first.id, bad), bad)
        self.assertIsNone(self.store.load_revision("../x", 1))
        self.assertEqual(self.store.revisions("nope"), [])
        self.assertEqual(self.store.revisions(self.store.save("T", "new").id), [])

    def test_cleanup_keeps_the_revisions(self):
        old = self.store.save("old", "x")
        __ = self.store.save("old", "y", doc_id=old.id)
        past = time.time() - 400 * 86400
        os.utime(self.store.directory / f"{old.id}.json", (past, past))
        os.utime(self.store.directory / "versions" / old.id / "1.json", (past, past))
        tmp = self.store.directory / "versions" / old.id / ".stray.tmp"
        tmp.write_text("x", encoding="utf-8")
        os.utime(tmp, (past, past))
        self.assertEqual(self.store.cleanup(), 1)
        self.assertFalse(tmp.exists())
        self.assertEqual(self.store.revisions(old.id), [1])
        self.assertEqual(self.store.load(old.id).markdown, "y")

    def test_deleted_document_published_again_starts_a_new_history(self):
        doc = self.store.save("T", "one")
        __ = self.store.save("T", "two", doc_id=doc.id)
        (self.store.directory / f"{doc.id}.json").unlink()
        again = self.store.save("T", "fresh", doc_id=doc.id)
        self.assertEqual(again.revision, 1)
        self.assertEqual(self.store.revisions(doc.id), [])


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
        self.assertRegex(body, r'<div class="table-wrap" data-h="[0-9a-f]{8}"><table>')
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
        self.site = Site(SiteConfig(self.tmp.name, 30, docs_dir=str(docs),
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
        self.assertIn("Document not found", page)
        self.assertNotIn("expire", page)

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

    async def _three_revisions(self) -> PublishedDocument:
        doc = self.docs.save("T", "# Guide\n\n## Ranks\n\nold text\n\n::widget[calc]\n", [WIDGET])
        __ = self.docs.save("T", "# Guide\n\n## Ranks\n\nnew text\n\n## Gear\n\nx\n\n::widget[calc]\n", [WIDGET],
                            doc_id=doc.id)
        return self.docs.save("T", "# Guide\n\n## Renamed\n\nnew text\n\n## Gear\n\nx\n", [], doc_id=doc.id)

    async def test_revision_pages(self):
        doc = await self._three_revisions()
        latest = await (await self.client.get(f"/d/{doc.id}")).text()
        self.assertIn(f'data-doc="{doc.id}" data-rev="3" data-latest="3" data-view="latest"', latest)
        self.assertIn(f'href="/d/{doc.id}/history"', latest)
        resp = await self.client.get(f"/d/{doc.id}/v/1")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["Content-Security-Policy"], DOC_CSP)
        page = await resp.text()
        self.assertIn("revision 1 of 3", page)
        self.assertIn("old text", page)
        self.assertIn(f'src="/d/{doc.id}/v/1/w/calc?v=1"', page)
        self.assertIn(f'href="/d/{doc.id}/v/1/raw"', page)
        self.assertNotIn("[changes]", page)
        self.assertIn(f"/d/{doc.id}/diff/1..2", await (await self.client.get(f"/d/{doc.id}/v/2")).text())
        raw = await self.client.get(f"/d/{doc.id}/v/1/raw")
        self.assertEqual(raw.headers["Content-Security-Policy"], "default-src 'none'; sandbox")
        self.assertIn("old text", await raw.text())
        widget = await self.client.get(f"/d/{doc.id}/v/2/w/calc")
        self.assertEqual(widget.status, 200)
        self.assertIn("sandbox allow-scripts", widget.headers["Content-Security-Policy"])
        current = await self.client.get(f"/d/{doc.id}/v/3", allow_redirects=False)
        self.assertEqual((current.status, current.headers["Location"]), (302, f"/d/{doc.id}"))
        for path in (f"/d/{doc.id}/v/4", f"/d/{doc.id}/v/0", f"/d/{doc.id}/v/x", f"/d/{doc.id}/v/3/w/calc",
                     f"/d/{doc.id}/v/9/raw", f"/d/{'f' * 16}/v/1", f"/d/{'f' * 16}/history"):
            self.assertEqual((await self.client.get(path)).status, 404, path)

    async def test_history_page(self):
        doc = await self._three_revisions()
        resp = await self.client.get(f"/d/{doc.id}/history")
        self.assertEqual(resp.status, 200)
        page = await resp.text()
        self.assertLess(page.index("Revision 3 (latest)"), page.index("Revision 2"))
        self.assertLess(page.index("Revision 2"), page.index("Revision 1"))
        self.assertIn("First published", page)
        self.assertIn("New or renamed sections: Renamed", page)
        self.assertIn("1 widget changed", page)
        self.assertIn(f'href="/d/{doc.id}/diff/2..3"', page)
        self.assertIn(f'href="/d/{doc.id}/v/1"', page)
        single = self.docs.save("T", "x")
        self.assertNotIn("[history]", await (await self.client.get(f"/d/{single.id}")).text())

    async def test_diff_pages(self):
        doc = await self._three_revisions()
        resp = await self.client.get(f"/d/{doc.id}/diff/1..3")
        self.assertEqual(resp.status, 200)
        page = await resp.text()
        self.assertIn('data-view="diff"', page)
        self.assertIn("Changes from revision 1 to 3", page)
        compare = json.loads(page.split('<script type="application/json" id="doc-compare">', 1)[1]
                             .split("</script>", 1)[0])
        old = self.docs.load_revision(doc.id, 1)
        self.assertEqual(set(compare), render_document(old).hashes)
        source = await (await self.client.get(f"/d/{doc.id}/diff/1..2?view=source")).text()
        self.assertIn('<span class="diff-del">-old text</span>', source)
        self.assertIn('<span class="diff-add">+new text</span>', source)
        middle = await (await self.client.get(f"/d/{doc.id}/diff/1..2")).text()
        self.assertIn(f'href="/d/{doc.id}/v/2"', middle)
        self.assertIn(f'src="/d/{doc.id}/v/2/w/calc', middle)
        for span in ("3..1", "2..2", "1..4", "0..2", "a..b", "1-2"):
            self.assertEqual((await self.client.get(f"/d/{doc.id}/diff/{span}")).status, 404, span)

    async def test_anchor_lookup(self):
        doc = await self._three_revisions()

        async def location(anchor: str) -> str:
            resp = await self.client.get(f"/d/{doc.id}/anchor/{anchor}", allow_redirects=False)
            self.assertEqual(resp.status, 302)
            return resp.headers["Location"]

        ranks = document_sections("## Ranks")[0].anchor
        gear = document_sections("## Gear")[0].anchor
        self.assertEqual(await location(ranks), f"/d/{doc.id}/v/2#{ranks}")
        self.assertEqual(await location(gear), f"/d/{doc.id}#{gear}")
        self.assertEqual(await location("zzzz"), f"/d/{doc.id}/history")
        self.assertEqual(await location("NOT-AN-ANCHOR"), f"/d/{doc.id}/history")

    async def test_without_documents(self):
        site = Site(SiteConfig(self.tmp.name, 30), PushStore())
        client = TestClient(TestServer(site.app()))
        await client.start_server()
        try:
            doc = self.docs.save("T", "x")
            self.assertEqual((await client.get(f"/d/{doc.id}")).status, 404)
        finally:
            await client.close()


class Anchors(unittest.TestCase):
    def test_anchor_depends_only_on_the_heading(self):
        before = {s.title: s.anchor for s in document_sections("# Guide\n\n## Ranks\n\ntext\n\n## Gear\n")}
        after = {s.title: s.anchor for s in document_sections(
            "# Guide\n\n## Intro\n\nnew\n\n## Gear\n\nmoved up\n\n## Ranks\n\nedited\n")}
        self.assertEqual(before["Ranks"], after["Ranks"])
        self.assertEqual(before["Gear"], after["Gear"])
        for anchor in after.values():
            self.assertRegex(anchor, ANCHOR_RE)
        # Markdown, case and spacing in the heading don't matter; its words do.
        self.assertEqual(document_sections("## The `players`  **query**")[0].anchor,
                         document_sections("## the players query")[0].anchor)
        self.assertNotEqual(document_sections("## Ranks!")[0].anchor, before["Ranks"])

    def test_repeated_headings_get_distinct_anchors(self):
        sections = document_sections("## Notes\n\n## Notes\n\n### Notes\n")
        anchors = [s.anchor for s in sections]
        self.assertEqual(len(set(anchors)), 3)
        self.assertEqual(anchors[0], document_sections("## Notes")[0].anchor)
        self.assertEqual([s.line for s in sections], [1, 3, 5])
        self.assertEqual([s.level for s in sections], [2, 2, 3])

    def test_footnote_ids_are_never_anchors(self):
        anchors = heading_anchors(f"heading {i}" for i in range(3000))
        self.assertEqual(len(set(anchors)), 3000)
        self.assertFalse([a for a in anchors if a.startswith("fn") and a[2:].isdigit()])

    def test_rendered_headings_carry_their_anchor_and_a_link(self):
        anchor = document_sections("## Tower ranks")[0].anchor
        body = render_markdown("## Tower ranks\n\n::: details More\n### Inside\n:::\n").body
        self.assertIn(f'<h2 id="{anchor}"', body)
        self.assertIn(f'<a class="heading-link" href="#{anchor}"', body)
        self.assertIn(f'id="{document_sections("### Inside")[0].anchor}"', body)
        self.assertEqual(section_anchors("no headings"), frozenset())


def _hashes(markdown: str, widgets: tuple[PublishedWidget, ...] = ()) -> frozenset[str]:
    return render_document(PublishedDocument(id="a" * 16, title="", markdown=markdown, widgets=widgets)).hashes


class BlockHashes(unittest.TestCase):
    def test_every_kind_of_block_is_hashed(self):
        body = render_markdown(
            "# H\n\npara\n\n```py\nx = 1\n```\n\n    indented\n\n```mermaid\nflowchart TD\nA-->B\n```\n\n"
            f"```chart\n{CHART}\n```\n\n$$\nx^2\n$$\n\n| a |\n| - |\n| 1 |\n\n> quote\n\n---\n\n"
            "::: details D\ninside\n:::\n\n::widget[nope]\n"
        ).body
        for marker in ('<h1 id=', '<p data-h=', 'class="code-wrap" data-lang="py" data-h=',
                       'class="code-wrap" data-h=', 'class="mermaid-wrap" data-h=', 'class="chart-wrap" data-h=',
                       'class="math-block" data-h=', 'class="table-wrap" data-h=', '<tr data-h=',
                       '<blockquote data-h=', '<hr data-h=', 'class="doc-details" data-h=',
                       'class="render-error" data-h='):
            self.assertIn(marker, body)
        self.assertRegex(body, r'<summary>D</summary>\n<p data-h="[0-9a-f]{8}">inside')

    def test_unchanged_blocks_keep_their_hash(self):
        old = _hashes("# T\n\nkeep\n\n1. one\n2. two\n3. three\n")
        new = _hashes("# T\n\nkeep\n\n1. zero\n2. one\n3. two\n4. three\n\nadded\n")
        self.assertEqual(len(new - old), 3, "the list, its new item and the new paragraph")
        self.assertTrue(old - new, "the old list itself changed")

    def test_widget_content_changes_its_hash(self):
        edited = PublishedWidget(id=WIDGET.id, title=WIDGET.title, html="<p>new</p>", height=WIDGET.height,
                                 libs=WIDGET.libs)
        self.assertNotEqual(_hashes("::widget[calc]", (WIDGET,)), _hashes("::widget[calc]", (edited,)))
        self.assertEqual(_hashes("::widget[calc]", (WIDGET,)), _hashes("::widget[calc]", (WIDGET,)))

    def test_source_diff_lines(self):
        old = PublishedDocument(id="a" * 16, title="A", markdown="one\ntwo\n", widgets=(WIDGET,), revision=1)
        new = PublishedDocument(id="a" * 16, title="B", markdown="one\nthree\n", revision=2)
        lines = diff_lines(old, new)
        self.assertIn("-two", lines)
        self.assertIn("+three", lines)
        self.assertIn("@@ widgets @@", lines)
        self.assertEqual(lines[-3:], ["@@ title @@", "-A", "+B"])
        self.assertEqual(diff_lines(old, old), [])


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
