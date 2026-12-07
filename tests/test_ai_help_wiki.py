"""Run with: python -m unittest tests.test_ai_help_wiki

Offline tests for Ravenfall wiki support: HTML parsing and Markdown conversion,
polite async WikiFetcher (against a local loopback aiohttp server), async dump
and KB git swap/commit semantics, KBStore wiki/ isolation, WikiStore sectioning,
aliases, outlines, search and verified_notes, CodeResearcher citation rules,
Orchestrator tool gating, config settings, and !aisync wiki / !aistatus.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

from aiohttp import web
from bs4 import BeautifulSoup
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot.ai_help.kb import KBError, KBStore
from bot.ai_help.memory import MemoryStore
from bot.ai_help.orchestrator import Orchestrator
from bot.ai_help.researcher import CodeResearcher, ResearchJob
from bot.ai_help.sandbox import SourceSandbox
from bot.ai_help.service import AiHelpService
from bot.ai_help.sync import SourceSyncer
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import AskContext, Requester
from bot.ai_help.wiki import (
    FetchError,
    LinkResolver,
    MarkdownConverter,
    PageMeta,
    WikiError,
    WikiFetcher,
    WikiRefresher,
    WikiStore,
    describe,
    dump_wiki,
    parse_news_index,
    parse_news_post,
    parse_page,
    parse_page_index,
    parse_recent_changes,
    render_document,
    slugify,
)
from bot.clients.session import close_session
from bot.cogs import ai_help as ai_help_cog
from bot.cogs.ai_help import AiHelpCog
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import TwitchMessageEvent
from bot.commands.global_context import GlobalContext
from bot.config import Settings
from database.models import Base
from tests.ai_help_fakes import ScriptedClient, calls, git, text
from tests.async_case import AsyncTestCase

CTX = AskContext(
    caller_username="alice",
    caller_user_id="1001",
    caller_role="user",
    channel_name="town1",
    channel_id="100",
    is_managed_town=True,
    message_id="msg-1",
)

ALLPAGES_HTML = """<!doctype html>
<html><body>
<ul class="rf-wiki__allpages">
  <li class=""><a href="/wiki/Armor">Armor</a></li>
  <li class="is-old"><a href="/wiki/Armor">Armour</a></li>
  <li class=""><a href="/wiki/Weapons">Weapons</a></li>
  <li class="is-old"><a href="/wiki/Weapons">Swords</a></li>
  <li class=""><a href="/wiki/Dungeons">Dungeons</a></li>
  <li class="is-old"><a href="/wiki/Dungeons">Gates</a></li>
  <li class=""><a href="/wiki/Special:RecentChanges">Recent changes</a></li>
</ul>
</body></html>
"""


def wiki_page_html(
    title: str,
    body_html: str,
    *,
    categories: tuple[str, ...] = ("Equipment",),
    updated: str = "2026-12-01",
    authors: str = "Ravenfall Team",
    revid: str = "rev-123",
) -> str:
    chips = "".join(f'<a href="/wiki/Category:{c}">{c}</a>' for c in categories)
    return (
        "<!doctype html><html><body>"
        '<main class="rf-wiki__main">'
        f'<h1 class="rf-wiki__title">{title}</h1>'
        f'<a href="/wiki/{title}?oldid={revid}">Permalink</a>'
        f'<article class="rf-wiki__body">{body_html}</article>'
        '<footer class="rf-wiki__foot">'
        f'<div class="rf-wiki__chips">{chips}</div>'
        f"<p>Written by {authors}. Last changed {updated}.</p>"
        "</footer>"
        "</main></body></html>"
    )


def recent_changes_html(*rows: tuple[str, str, str, str]) -> str:
    """Build ``Special:RecentChanges`` HTML from (timestamp, path, title, diff) rows."""
    body = "".join(
        f"<tr><td>{ts}</td>"
        f'<td><a href="{path}">{title}</a></td>'
        "<td>Ravenfall Team</td><td>Edit</td>"
        f'<td class="rf-wiki__links"><a href="{path}?diff={diff}">Changes</a>'
        f'<a href="{path}?action=history">History</a></td></tr>'
        for ts, path, title, diff in rows
    )
    return (
        '<html><body><main class="rf-wiki__main">'
        '<table class="rf-wiki__history"><thead><tr><th>When (UTC)</th><th>Page</th>'
        "<th>Who</th><th>What</th><th></th></tr></thead>"
        f"<tbody>{body}</tbody></table></main></body></html>"
    )


def allpages_html(
    pages: list[tuple[str, str]],
    aliases: dict[str, list[str]] | None = None,
) -> str:
    """Build ``Special:AllPages`` HTML from (path, title) pages and alias titles."""
    items = [f'<li class=""><a href="{path}">{title}</a></li>' for path, title in pages]
    for path, titles in (aliases or {}).items():
        items.extend(f'<li class="is-old"><a href="{path}">{title}</a></li>' for title in titles)
    return f'<html><body><ul class="rf-wiki__allpages">{"".join(items)}</ul></body></html>'


def sample_wiki_responses(*, armor_text: str = "Bronze chest gives 14 armor.") -> dict[str, str]:
    """Three-page wiki as the offline fetcher sees it."""
    return {
        "/wiki/Special:AllPages": ALLPAGES_HTML,
        "/wiki/Armor": wiki_page_html(
            "Armor",
            f"<p>{armor_text}</p><h2>Bronze</h2><p>Bronze set info.</p>",
            categories=("Equipment",),
        ),
        "/wiki/Weapons": wiki_page_html(
            "Weapons",
            '<p>See <a href="/wiki/Armour">Armour</a> for defense.</p>',
            categories=("Equipment",),
        ),
        "/wiki/Dungeons": wiki_page_html(
            "Dungeons",
            "<p>Dungeons are gates.</p><h2>Auto join</h2><p>Costs 5 coins per combat level.</p>",
            categories=("Ravenfall",),
        ),
    }


def convert_fragment(html: str, resolver=None) -> str:
    body = BeautifulSoup(f"<article>{html}</article>", "html.parser").article
    assert body is not None
    return MarkdownConverter(resolver).convert(body)


class FakeFetcher:
    """In-memory async fetcher that returns scripted HTML or raises FetchError."""

    def __init__(self, responses: dict[str, str | Exception]) -> None:
        self.responses = dict(responses)
        self.requested: list[str] = []

    async def get(self, path: str) -> str:
        self.requested.append(path)
        item = self.responses.get(path)
        if item is None:
            raise FetchError(f"missing {path}", status_code=404)
        if isinstance(item, Exception):
            raise item
        return item


# ---------------------------------------------------------------------------
# Ported dumper unit tests (slugs, markdown, parse, link rewriting, describe)
# ---------------------------------------------------------------------------


class SlugAndParseTests(unittest.TestCase):
    def test_slugify_cases(self):
        self.assertEqual(slugify("/wiki/Combat_skills"), "combat-skills")
        self.assertEqual(slugify("/wiki/Category:Items"), "category-items")
        self.assertEqual(slugify("/wiki/Ravenfall_Wiki:Data_blocks"), "ravenfall-wiki-data-blocks")
        self.assertEqual(slugify("/wiki/Weapons?action=history#bows"), "weapons")

    def test_allpages_separates_aliases_and_skips_special(self):
        index = parse_page_index(ALLPAGES_HTML)
        self.assertEqual([p.path for p in index.pages], ["/wiki/Armor", "/wiki/Weapons", "/wiki/Dungeons"])
        self.assertEqual(index.aliases["/wiki/Armor"], ["Armour"])
        self.assertEqual(index.aliases["/wiki/Weapons"], ["Swords"])
        self.assertEqual(index.aliases["/wiki/Dungeons"], ["Gates"])

    def test_parse_recent_changes_rows_and_skips_special(self):
        html = recent_changes_html(
            ("2026-12-02 16:05", "/wiki/Skill_trees", "Skill trees", "abc-1"),
            ("2026-12-02 16:04", "/wiki/Special:AllPages", "Recent changes", "def-2"),
            ("2026-12-02 16:03", "/wiki/Armor", "Armor", "ghi-3"),
        )
        changes = parse_recent_changes(html)
        self.assertEqual([c.path for c in changes], ["/wiki/Skill_trees", "/wiki/Armor"])
        self.assertEqual(changes[0].key, "2026-12-02 16:05|/wiki/Skill_trees|abc-1")
        self.assertEqual(changes[1].title, "Armor")
        self.assertEqual(changes[1].diff, "ghi-3")

    def test_parse_page_extracts_metadata(self):
        html = wiki_page_html(
            "Armor",
            "<p>Armor reduces damage.</p>",
            categories=("Equipment", "Combat"),
            updated="2026-11-30",
            authors="Alice, Bob (first on the old wiki)",
            revid="abc-42",
        )
        meta, body = parse_page(html, "/wiki/Armor", aliases=["Armour", "Armour"])
        self.assertEqual(meta.title, "Armor")
        self.assertEqual(meta.slug, "armor")
        self.assertEqual(meta.categories, ["Equipment", "Combat"])
        self.assertEqual(meta.aliases, ["Armour"])
        self.assertEqual(meta.updated, "2026-11-30")
        self.assertEqual(meta.authors, "Alice, Bob")
        self.assertEqual(meta.revid, "abc-42")
        self.assertEqual(meta.license, "CC BY-SA 3.0")
        self.assertIn("Armor reduces damage", body.get_text())


class MarkdownConverterTests(unittest.TestCase):
    def test_headings_paragraph_and_inline(self):
        md = convert_fragment(
            "<h2>Melee</h2><p>A <strong>sword</strong> is <em>sharp</em> and "
            "<code>!equip</code> works.</p>"
        )
        self.assertIn("## Melee", md)
        self.assertIn("A **sword** is *sharp* and `!equip` works.", md)

    def test_link_rewriting_with_aliases_and_anchors(self):
        resolver = LinkResolver("https://www.ravenfall.stream", {"/wiki/Armor": "armor", "/wiki/Weapons": "weapons"})
        resolver.add_aliases({"/wiki/Armor": ["Armour"]}, {"/wiki/Armor": "armor"})
        md = convert_fragment(
            '<p><a href="/wiki/Armour#class-gear">Class gear</a>, '
            '<a href="/wiki/Unknown">Unknown</a>, '
            '<a href="/items/1">Item</a>, '
            '<a href="https://example.com">Site</a></p>',
            resolver,
        )
        self.assertIn("[Class gear](armor.md#class-gear)", md)
        self.assertIn("[Unknown](https://www.ravenfall.stream/wiki/Unknown)", md)
        self.assertIn("[Item](https://www.ravenfall.stream/items/1)", md)
        self.assertIn("[Site](https://example.com)", md)

    def test_tables_drop_icon_and_picture_columns_escape_pipes_and_repeat_colspan(self):
        md = convert_fragment(
            "<table><thead><tr><th></th><th>Picture</th><th>Item</th><th>Note</th><th>Extra</th></tr></thead>"
            '<tbody><tr><td><img src="/a.png" alt=""></td>'
            '<td><a href="/wiki/X"><img alt="X" src="/b.png"></a></td>'
            '<td><a href="/items/1"><img src="/c.png" alt="">Sword</a></td>'
            '<td colspan="2">x|y</td></tr></tbody></table>'
        )
        self.assertIn("| Item | Note | Extra |", md)
        self.assertNotIn("Picture", md)
        self.assertNotIn("a.png", md)
        self.assertIn(r"| [Sword](/items/1) | x\|y | x\|y |", md)

    def test_nested_list_and_code_block(self):
        md = convert_fragment("<ul><li>One<ul><li>Two</li></ul></li><li>Three</li></ul><pre>a * b\nc</pre>")
        self.assertIn("- One", md)
        self.assertIn("    - Two", md)
        self.assertIn("```\na * b\nc\n```", md)

    def test_item_card_and_definition_list(self):
        md = convert_fragment(
            '<div class="rf-wikiitem"><div class="rf-wikiitem__head">'
            '<img class="rf-wikiitem__pic" src="/x.png" alt="">'
            '<div><a class="rf-wikiitem__name" href="/items/1">Rune Sword</a>'
            '<span class="rf-wikiitem__kind">One Handed Sword</span></div></div>'
            '<dl class="rf-wikiitem__facts"><div><dt>Needs</dt><dd>Attack 70</dd></div>'
            "</dl></div>"
        )
        self.assertIn("**Rune Sword** — One Handed Sword", md)
        self.assertIn("- **Needs:** Attack 70", md)

    def test_toc_stripping_image_links_and_thumbnail_caption(self):
        md = convert_fragment(
            '<details class="rf-wiki__toc"><summary>Contents</summary>'
            '<ol><li><a href="#x">X</a></li></ol></details>'
            '<p><a href="/wiki/Ravenfall"><img alt="Ravenfall" src="/x.png"></a></p>'
            '<p><span class="rf-wiki__thumb"><img src="/imgs/x.png" alt="Ring">'
            '<span class="rf-wiki__caption">Phantom Ring</span></span></p>'
        )
        self.assertNotIn("Contents", md)
        self.assertNotIn("x.png", md)
        self.assertIn("*Phantom Ring*", md)

    def test_describe_and_render_document(self):
        md = "# Title\n\n## Section\n\n| a | b |\n| --- | --- |\n\nA [sword](weapons.md) is **sharp**.\n"
        self.assertEqual(describe(md), "A sword is sharp.")
        truncated = describe("word " * 100, limit=20)
        self.assertTrue(truncated.endswith("…"))
        self.assertLessEqual(len(truncated), 20)

        meta = PageMeta(
            title="Weapons",
            slug="weapons",
            path="/wiki/Weapons",
            url="https://example.test/wiki/Weapons",
            categories=["Equipment"],
            aliases=["Swords"],
            updated="2026-12-01",
            revid="abc",
            authors="Someone",
        )
        doc = render_document(meta, "Body text.\n", "Body text.")
        self.assertTrue(doc.startswith("---\n"))
        self.assertIn('title: "Weapons"', doc)
        self.assertIn('aliases: ["Swords"]', doc)
        self.assertIn("# Weapons\n\nBody text.", doc)

    def test_fetch_error_transient_classification(self):
        self.assertTrue(FetchError("connection reset").is_transient)
        self.assertTrue(FetchError("boom", 503).is_transient)
        self.assertTrue(FetchError("slow down", 429).is_transient)
        self.assertFalse(FetchError("missing", 404).is_transient)


# ---------------------------------------------------------------------------
# WikiFetcher tests (local loopback aiohttp server, polite delay & backoff)
# ---------------------------------------------------------------------------


class WikiFetcherTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.seen_headers: list[dict[str, str]] = []
        self.responses: list[tuple[int, str]] = []

        async def handler(request: web.Request) -> web.Response:
            self.seen_headers.append(dict(request.headers))
            status, body = self.responses.pop(0)
            return web.Response(status=status, text=body)

        app = web.Application()
        app.router.add_get("/{tail:.*}", handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def asyncTearDown(self):
        await close_session()
        await self.runner.cleanup()

    async def test_user_agent_polite_delay_and_backoff_retries(self):
        sleeps: list[float] = []
        now = [100.0]

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += seconds

        self.responses = [(503, "restarting"), (429, "slow"), (200, "<html>ok</html>"), (200, "<html>two</html>")]
        fetcher = WikiFetcher(
            self.base_url,
            user_agent="custom-bot-ua/2.0",
            delay=1.0,
            retries=3,
            sleep=fake_sleep,
            clock=lambda: now[0],
        )
        body1 = await fetcher.get("/wiki/Armor")
        body2 = await fetcher.get("/wiki/Weapons")
        self.assertEqual(body1, "<html>ok</html>")
        self.assertEqual(body2, "<html>two</html>")
        self.assertEqual(self.seen_headers[0]["User-Agent"], "custom-bot-ua/2.0")
        # Backoff sleeps (2.0, 4.0) plus polite delay (1.0) before the second page
        self.assertIn(2.0, sleeps)
        self.assertIn(4.0, sleeps)
        self.assertIn(1.0, sleeps)

    async def test_404_is_not_retried(self):
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        self.responses = [(404, "not found")]
        fetcher = WikiFetcher(self.base_url, retries=3, sleep=fake_sleep)
        with self.assertRaises(FetchError) as ctx:
            __ = await fetcher.get("/wiki/Missing")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertFalse(ctx.exception.is_transient)
        self.assertEqual(len(self.seen_headers), 1)
        self.assertEqual(sleeps, [])


# ---------------------------------------------------------------------------
# Async dump, KBStore wiki/ isolation, swap + commit semantics
# ---------------------------------------------------------------------------


class WikiDumpAndKBStoreTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "kb"
        self.kb = KBStore(self.root)
        await self.kb.ensure_repo()

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def commits(self) -> list[str]:
        return git(self.root, "log", "--format=%s").splitlines()

    def sample_responses(self, *, armor_text: str = "Bronze chest gives 14 armor.") -> dict[str, str]:
        return sample_wiki_responses(armor_text=armor_text)

    async def test_refresher_dumps_swaps_commits_and_skips_unchanged(self):
        store = WikiStore(self.kb.wiki_dir, kb=self.kb)
        fetcher = FakeFetcher(self.sample_responses())
        refresher = WikiRefresher(self.kb, store, fetcher=fetcher)

        res1 = await refresher.refresh()
        self.assertTrue(res1.ok)
        self.assertEqual(res1.page_count, 3)
        self.assertEqual(res1.changed_pages, 3)
        self.assertIsNotNone(res1.commit_sha)
        self.assertEqual(self.commits()[0], "kb(wiki): refresh 3 pages changed")
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertEqual(store.page_count, 3)
        # Rewritten alias link in weapons.md
        weapons_md = (self.kb.wiki_dir / "weapons.md").read_text(encoding="utf-8")
        self.assertIn("[Armour](armor.md)", weapons_md)

        # Second refresh with identical content must not commit
        commit_count_before = len(self.commits())
        res2 = await refresher.refresh()
        self.assertTrue(res2.ok)
        self.assertEqual(res2.changed_pages, 0)
        self.assertIsNone(res2.commit_sha)
        self.assertEqual(len(self.commits()), commit_count_before)

        # Third refresh where one page changes commits "1 pages changed"
        refresher._fetcher = FakeFetcher(self.sample_responses(armor_text="Bronze chest gives 15 armor."))
        res3 = await refresher.refresh()
        self.assertTrue(res3.ok)
        self.assertEqual(res3.changed_pages, 1)
        self.assertIsNotNone(res3.commit_sha)
        self.assertEqual(self.commits()[0], "kb(wiki): refresh 1 pages changed")

    async def test_aborted_or_partial_dump_leaves_existing_wiki_untouched(self):
        store = WikiStore(self.kb.wiki_dir, kb=self.kb)
        refresher = WikiRefresher(self.kb, store, fetcher=FakeFetcher(self.sample_responses()))
        first = await refresher.refresh()
        self.assertTrue(first.ok)
        original_armor = (self.kb.wiki_dir / "armor.md").read_text(encoding="utf-8")
        commits_before = self.commits()

        # 3 consecutive transient network errors -> aborted
        failing = FakeFetcher({
            "/wiki/Special:AllPages": ALLPAGES_HTML,
            "/wiki/Armor": FetchError("timeout"),
            "/wiki/Weapons": FetchError("502", status_code=502),
            "/wiki/Dungeons": FetchError("503", status_code=503),
        })
        refresher._fetcher = failing
        aborted_res = await refresher.refresh()
        self.assertTrue(aborted_res.aborted)
        self.assertFalse(aborted_res.ok)
        self.assertIsNotNone(refresher.last_error)
        self.assertEqual((self.kb.wiki_dir / "armor.md").read_text(encoding="utf-8"), original_armor)
        self.assertEqual(self.commits(), commits_before)
        self.assertEqual(store.page_count, 3)

        # Partial failure (1 page 404, 2 succeed) -> incomplete, existing wiki untouched
        partial = FakeFetcher({
            **self.sample_responses(armor_text="NEW UNCOMMITTED TEXT"),
            "/wiki/Dungeons": FetchError("missing", status_code=404),
        })
        refresher._fetcher = partial
        partial_res = await refresher.refresh()
        self.assertFalse(partial_res.aborted)
        self.assertFalse(partial_res.ok)
        self.assertEqual(len(partial_res.errors), 1)
        self.assertEqual((self.kb.wiki_dir / "armor.md").read_text(encoding="utf-8"), original_armor)
        self.assertEqual(self.commits(), commits_before)

        # KBStore.replace_wiki directly refuses incomplete manifest
        with tempfile.TemporaryDirectory() as tmp_stage:
            stage = Path(tmp_stage)
            __ = await dump_wiki(partial, stage)
            with self.assertRaises(KBError):
                __ = await self.kb.replace_wiki(stage)

    async def test_kb_store_ignores_and_refuses_wiki_everywhere(self):
        store = WikiStore(self.kb.wiki_dir, kb=self.kb)
        refresher = WikiRefresher(self.kb, store, fetcher=FakeFetcher(self.sample_responses()))
        __ = await refresher.refresh()

        # Write one normal KB note citing wiki:armor.md
        __ = await self.kb.write_note(
            "game/armor-formula.md",
            title="Armor Formula",
            summary="Verified armor damage reduction.",
            body="Verified in code.",
            sources=["ravennest:src/Combat.cs", "wiki:armor.md"],
            updated_by="researcher",
            commit_message="kb: armor formula",
        )

        notes = await self.kb.list_notes()
        self.assertEqual([n.path for n in notes], ["game/armor-formula.md"])

        index_md = await self.kb.index_text()
        self.assertNotIn("wiki/armor.md", index_md)
        self.assertNotIn("wiki/index.md", index_md)
        self.assertIn("game/armor-formula.md", index_md)

        # kb_search must not return wiki pages
        hits = await self.kb.search("Bronze chest")
        self.assertEqual(hits, [])

        # read_note, read_notes_for_tool, write_note, delete_note, mark_stale all refuse wiki/
        with self.assertRaises(KBError):
            __ = await self.kb.read_note("wiki/armor.md")
        tool_out = await self.kb.read_notes_for_tool(["wiki/armor.md"])
        self.assertIn("error", tool_out["wiki/armor.md"])
        with self.assertRaises(KBError):
            __ = await self.kb.write_note(
                "wiki/armor.md",
                title="Hack",
                summary="No",
                body="No",
                sources=["ravennest:src/A.cs"],
                updated_by="researcher",
                commit_message="no",
            )
        with self.assertRaises(KBError):
            __ = await self.kb.delete_note("wiki/armor.md", "cleanup")
        flagged, sha = await self.kb.mark_stale([("wiki/armor.md", "reason")], "kb(stale): {n}")
        self.assertEqual(flagged, [])
        self.assertIsNone(sha)

        # Wiki refresh must NOT mark any KB note stale
        refresher._fetcher = FakeFetcher(self.sample_responses(armor_text="Updated armor wiki text."))
        __ = await refresher.refresh()
        note = await self.kb.read_note("game/armor-formula.md")
        assert note is not None
        self.assertFalse(note.stale)


class WikiIncrementalSyncTests(AsyncTestCase):
    """Refreshes fetch only the pages edited since the last sync."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "kb"
        self.kb = KBStore(self.root)
        await self.kb.ensure_repo()

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def commits(self) -> list[str]:
        return git(self.root, "log", "--format=%s").splitlines()

    def manifest(self) -> dict:
        return json.loads((self.kb.wiki_dir / "manifest.json").read_text(encoding="utf-8"))

    def base_changes(self) -> str:
        return recent_changes_html(
            ("2026-12-01 10:00", "/wiki/Armor", "Armor", "rev-armor-1"),
            ("2026-11-30 10:00", "/wiki/Weapons", "Weapons", "rev-weapons-1"),
        )

    async def seed(self) -> tuple[WikiStore, WikiRefresher]:
        store = WikiStore(self.kb.wiki_dir, kb=self.kb)
        refresher = WikiRefresher(
            self.kb,
            store,
            fetcher=FakeFetcher({
                **sample_wiki_responses(),
                "/wiki/Special:RecentChanges": self.base_changes(),
            }),
        )
        first = await refresher.refresh()
        self.assertTrue(first.ok)
        self.assertFalse(first.incremental)
        self.assertEqual(first.fetched_pages, 3)
        return store, refresher

    async def test_incremental_sync_fetches_only_changed_pages(self):
        store, refresher = await self.seed()
        self.assertEqual(self.manifest()["changes_cursor"], "2026-12-01 10:00|/wiki/Armor|rev-armor-1")
        weapons_before = (self.kb.wiki_dir / "weapons.md").read_bytes()
        commits_before = len(self.commits())

        responses = {
            **sample_wiki_responses(armor_text="Bronze chest gives 16 armor."),
            "/wiki/Special:RecentChanges": recent_changes_html(
                ("2026-12-02 09:00", "/wiki/Armor", "Armor", "rev-armor-2"),
                ("2026-12-01 10:00", "/wiki/Armor", "Armor", "rev-armor-1"),
                ("2026-11-30 10:00", "/wiki/Weapons", "Weapons", "rev-weapons-1"),
            ),
        }
        fetcher = FakeFetcher(responses)
        refresher._fetcher = fetcher
        second = await refresher.refresh()
        self.assertTrue(second.ok)
        self.assertTrue(second.incremental)
        self.assertEqual(second.fetched_pages, 1)
        self.assertEqual(
            fetcher.requested,
            ["/wiki/Special:AllPages", "/wiki/Special:RecentChanges", "/news", "/wiki/Armor"],
        )
        self.assertEqual(second.changed_pages, 1)
        self.assertEqual(self.commits()[0], "kb(wiki): refresh 1 pages changed")
        self.assertEqual(len(self.commits()), commits_before + 1)
        self.assertIn("16 armor", (self.kb.wiki_dir / "armor.md").read_text(encoding="utf-8"))
        self.assertEqual((self.kb.wiki_dir / "weapons.md").read_bytes(), weapons_before)
        self.assertEqual(store.page_count, 3)
        self.assertEqual(self.manifest()["changes_cursor"], "2026-12-02 09:00|/wiki/Armor|rev-armor-2")

        # A second incremental pass with no new rows fetches nothing and commits nothing.
        idle = FakeFetcher(responses)
        refresher._fetcher = idle
        third = await refresher.refresh()
        self.assertTrue(third.ok)
        self.assertEqual(third.fetched_pages, 0)
        self.assertEqual(third.changed_pages, 0)
        self.assertIsNone(third.commit_sha)
        self.assertEqual(idle.requested, ["/wiki/Special:AllPages", "/wiki/Special:RecentChanges", "/news"])
        self.assertEqual(len(self.commits()), commits_before + 1)

    async def test_falls_back_to_full_dump_when_cursor_is_not_listed(self):
        store, refresher = await self.seed()
        fetcher = FakeFetcher({
            **sample_wiki_responses(armor_text="Armor rewritten."),
            "/wiki/Special:RecentChanges": recent_changes_html(
                ("2026-12-02 09:00", "/wiki/Dungeons", "Dungeons", "rev-dungeons-2"),
            ),
        })
        refresher._fetcher = fetcher
        res = await refresher.refresh()
        self.assertTrue(res.ok)
        self.assertFalse(res.incremental)
        self.assertEqual(res.fetched_pages, 3)
        self.assertIn("/wiki/Armor", fetcher.requested)
        self.assertEqual(self.manifest()["changes_cursor"], "2026-12-02 09:00|/wiki/Dungeons|rev-dungeons-2")

    async def test_falls_back_when_previous_manifest_has_no_cursor(self):
        store = WikiStore(self.kb.wiki_dir, kb=self.kb)
        # Old-format dump: no changes_cursor, so the first incremental attempt is a full walk.
        legacy = FakeFetcher(sample_wiki_responses())
        refresher = WikiRefresher(self.kb, store, fetcher=legacy)
        first = await refresher.refresh()
        self.assertTrue(first.ok)
        self.assertFalse(first.incremental)
        self.assertIsNone(self.manifest()["changes_cursor"])

        full = FakeFetcher({
            **sample_wiki_responses(),
            "/wiki/Special:RecentChanges": self.base_changes(),
        })
        refresher._fetcher = full
        second = await refresher.refresh()
        self.assertTrue(second.ok)
        self.assertFalse(second.incremental)
        self.assertEqual(second.fetched_pages, 3)
        self.assertEqual(self.manifest()["changes_cursor"], "2026-12-01 10:00|/wiki/Armor|rev-armor-1")

    async def test_drops_pages_that_left_the_allpages_index(self):
        store, refresher = await self.seed()
        without_dungeons = allpages_html(
            [("/wiki/Armor", "Armor"), ("/wiki/Weapons", "Weapons")],
            aliases={"/wiki/Armor": ["Armour"], "/wiki/Weapons": ["Swords"]},
        )
        fetcher = FakeFetcher({
            **sample_wiki_responses(),
            "/wiki/Special:AllPages": without_dungeons,
            "/wiki/Special:RecentChanges": self.base_changes(),
        })
        refresher._fetcher = fetcher
        res = await refresher.refresh()
        self.assertTrue(res.ok)
        self.assertTrue(res.incremental)
        self.assertEqual(res.fetched_pages, 0)
        self.assertEqual(res.page_count, 2)
        self.assertEqual(res.changed_pages, 1)
        self.assertFalse((self.kb.wiki_dir / "dungeons.md").exists())
        self.assertEqual(store.page_count, 2)
        self.assertEqual(self.commits()[0], "kb(wiki): refresh 1 pages changed")

    async def test_fetches_a_new_page_missing_from_recent_changes(self):
        store, refresher = await self.seed()
        with_boats = allpages_html(
            [
                ("/wiki/Armor", "Armor"),
                ("/wiki/Boats", "Boats"),
                ("/wiki/Weapons", "Weapons"),
                ("/wiki/Dungeons", "Dungeons"),
            ],
            aliases={
                "/wiki/Armor": ["Armour"],
                "/wiki/Weapons": ["Swords"],
                "/wiki/Dungeons": ["Gates"],
            },
        )
        fetcher = FakeFetcher({
            **sample_wiki_responses(),
            "/wiki/Special:AllPages": with_boats,
            "/wiki/Special:RecentChanges": self.base_changes(),
            "/wiki/Boats": wiki_page_html("Boats", "<p>Boats are new.</p>", categories=("Ravenfall",)),
        })
        refresher._fetcher = fetcher
        res = await refresher.refresh()
        self.assertTrue(res.ok)
        self.assertTrue(res.incremental)
        self.assertEqual(res.fetched_pages, 1)
        self.assertIn("/wiki/Boats", fetcher.requested)
        self.assertNotIn("/wiki/Armor", fetcher.requested)
        self.assertTrue((self.kb.wiki_dir / "boats.md").is_file())
        self.assertEqual(res.page_count, 4)
        self.assertEqual(store.page_count, 4)

    async def test_limited_dump_records_no_sync_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            fetcher = FakeFetcher({
                **sample_wiki_responses(),
                "/wiki/Special:RecentChanges": self.base_changes(),
            })
            res = await dump_wiki(fetcher, stage, limit=2)
            self.assertEqual(res.fetched, 2)
            self.assertNotIn("/wiki/Special:RecentChanges", fetcher.requested)
            manifest = json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
            self.assertIsNone(manifest["changes_cursor"])


# ---------------------------------------------------------------------------
# News posts (/news) mirrored next to the wiki pages
# ---------------------------------------------------------------------------


def news_index_html(*posts: tuple[str, str]) -> str:
    """Build ``/news`` HTML from (slug, title) posts, newest first."""
    cards = "".join(
        '<article class="rf-post"><div class="rf-post__meta"><span class="rf-badge">Update</span>'
        "<span>6 December 2026</span></div>"
        f'<h2 class="rf-post__title"><a href="/news/{slug}">{title}</a></h2>'
        f'<a class="rf-post__more" href="/news/{slug}">Read it</a></article>'
        for slug, title in posts
    )
    return f'<html><body><div class="rf-stack">{cards}</div></body></html>'


def news_post_html(
    title: str,
    body_html: str,
    *,
    kind: str = "Update",
    published: str = "6 December 2026",
    effective: str | None = None,
    by: str = "Zerratar",
) -> str:
    when = (
        f'<span class="rf-post__when"><i class="fa-solid fa-calendar-day"></i> {effective}</span>'
        if effective
        else ""
    )
    return (
        "<html><body>"
        f'<div class="top-section"><div class="hero-text"><h1>{title}</h1></div></div>'
        '<article class="rf-prose rf-md">'
        f'<div class="rf-post__meta"><span class="rf-badge">{kind}</span><span>{published}</span>{when}</div>'
        f'<p class="rf-lead">Lead for {title}.</p>{body_html}'
        f'<p class="rf-meta rf-post__by">{by}</p>'
        "</article></body></html>"
    )


WINTER = "ravenfall-0-9-8-3-the-winter-festival"
HOTFIX = "ravenfall-0-9-8-1-a-quick-hotfix"


def sample_news_responses(*, winter_text: str = "Snow falls on the islands.") -> dict[str, str]:
    return {
        "/news": news_index_html(
            (WINTER, "Ravenfall 0.9.8.3: the winter festival"),
            (HOTFIX, "Ravenfall 0.9.8.1: a quick hotfix"),
        ),
        f"/news/{WINTER}": news_post_html(
            "Ravenfall 0.9.8.3: the winter festival",
            f'<h2>The festival</h2><p>{winter_text} See <a href="/wiki/Armor">Armor</a>.</p>',
        ),
        f"/news/{HOTFIX}": news_post_html(
            "Ravenfall 0.9.8.1: a quick hotfix",
            f'<p>Fixes. Read <a href="/news/{WINTER}">the festival post</a>.</p>',
            published="2 December 2026",
            by="Zerratar, updated 3 December 2026",
        ),
    }


class NewsParseTests(unittest.TestCase):
    def test_index_lists_each_post_once(self):
        refs = parse_news_index(sample_news_responses()["/news"])
        self.assertEqual([r.path for r in refs], [f"/news/{WINTER}", f"/news/{HOTFIX}"])
        self.assertEqual(refs[0].title, "Ravenfall 0.9.8.3: the winter festival")
        self.assertEqual(refs[0].url, f"https://www.ravenfall.stream/news/{WINTER}")

    def test_post_meta_header_and_body(self):
        html = news_post_html(
            "Marketplace fee",
            "<p>A fee is coming.</p>",
            kind="Heads up",
            effective="Takes effect 1 January 2027",
            by="Zerratar, updated 7 December 2026",
        )
        meta, body, header = parse_news_post(html, "/news/marketplace-fee")
        self.assertEqual(meta.title, "Marketplace fee")
        self.assertEqual(meta.slug, "news-marketplace-fee")
        self.assertEqual(meta.categories, ["News"])
        self.assertEqual(meta.authors, "Zerratar")
        self.assertEqual(meta.updated, "2026-12-07")
        self.assertEqual(
            header,
            "News post (Heads up), published 2026-12-06, updated 2026-12-07, "
            "takes effect 1 January 2027.",
        )
        text = body.get_text(" ", strip=True)
        self.assertIn("A fee is coming.", text)
        self.assertNotIn("Zerratar", text)
        self.assertNotIn("Heads up", text)

    def test_missing_post_body_raises(self):
        with self.assertRaises(ValueError):
            __ = parse_news_post("<html><body><h1>Nope</h1></body></html>", "/news/gone")


class WikiNewsSyncTests(AsyncTestCase):
    """The wiki sync mirrors the news posts, and news problems never block it."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "kb"
        self.kb = KBStore(self.root)
        await self.kb.ensure_repo()
        self.store = WikiStore(self.kb.wiki_dir, kb=self.kb)
        self.changes = recent_changes_html(
            ("2026-12-01 10:00", "/wiki/Armor", "Armor", "rev-armor-1"),
        )

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def responses(self, **news_kwargs) -> dict[str, str | Exception]:
        return {
            **sample_wiki_responses(),
            "/wiki/Special:RecentChanges": self.changes,
            **sample_news_responses(**news_kwargs),
        }

    def manifest(self) -> dict:
        return json.loads((self.kb.wiki_dir / "manifest.json").read_text(encoding="utf-8"))

    def winter_md(self) -> str:
        return (self.kb.wiki_dir / f"news-{WINTER}.md").read_text(encoding="utf-8")

    async def seed(self) -> WikiRefresher:
        refresher = WikiRefresher(self.kb, self.store, fetcher=FakeFetcher(self.responses()))
        first = await refresher.refresh()
        self.assertTrue(first.ok)
        self.assertEqual(first.page_count, 5)
        return refresher

    async def test_posts_are_pages_in_the_news_category(self):
        await self.seed()
        winter = self.winter_md()
        self.assertIn('categories: ["News"]', winter)
        self.assertIn("*News post (Update), published 2026-12-06.*", winter)
        self.assertIn("Lead for Ravenfall 0.9.8.3", winter)
        self.assertIn("[Armor](armor.md)", winter)
        hotfix = (self.kb.wiki_dir / f"news-{HOTFIX}.md").read_text(encoding="utf-8")
        self.assertIn(f"[the festival post](news-{WINTER}.md)", hotfix)
        self.assertIn('updated: "2026-12-03"', hotfix)
        self.assertIn("## News", (self.kb.wiki_dir / "index.md").read_text(encoding="utf-8"))
        self.assertEqual(self.manifest()["news_errors"], [])

        hits = await self.store.search("winter festival snow")
        self.assertEqual(hits[0]["slug"], f"news-{WINTER}")
        page = await self.store.read("Ravenfall 0.9.8.3: the winter festival")
        self.assertIn("Snow falls", json.dumps(page))

    async def test_incremental_sync_refetches_posts_and_commits_edits(self):
        refresher = await self.seed()
        fetcher = FakeFetcher(self.responses(winter_text="Blizzards too."))
        refresher._fetcher = fetcher
        res = await refresher.refresh()
        self.assertTrue(res.ok)
        self.assertTrue(res.incremental)
        self.assertEqual(res.changed_pages, 1)
        self.assertNotIn("/wiki/Armor", fetcher.requested)
        self.assertIn(f"/news/{WINTER}", fetcher.requested)
        self.assertIn("Blizzards too.", self.winter_md())

    async def test_news_index_failure_keeps_previous_posts(self):
        refresher = await self.seed()
        before = self.winter_md()
        responses = self.responses(winter_text="Never fetched.")
        responses["/news"] = FetchError("503", status_code=503)
        fetcher = FakeFetcher(responses)
        refresher._fetcher = fetcher
        res = await refresher.refresh()
        self.assertTrue(res.ok)
        self.assertEqual(res.page_count, 5)
        self.assertNotIn(f"/news/{WINTER}", fetcher.requested)
        self.assertEqual(self.winter_md(), before)

        # A full dump (the cursor is gone from recent changes) keeps them too.
        self.changes = recent_changes_html(("2026-12-03 10:00", "/wiki/Weapons", "Weapons", "rev-w-2"))
        responses = self.responses()
        responses["/news"] = FetchError("503", status_code=503)
        refresher._fetcher = FakeFetcher(responses)
        full = await refresher.refresh()
        self.assertTrue(full.ok)
        self.assertFalse(full.incremental)
        self.assertEqual(full.page_count, 5)
        self.assertEqual(self.winter_md(), before)
        self.assertEqual(self.manifest()["news_errors"][0]["path"], "/news")

    async def test_failed_post_keeps_its_copy_and_new_failed_post_is_skipped(self):
        refresher = await self.seed()
        before = self.winter_md()
        responses = self.responses()
        responses["/news"] = news_index_html(
            ("brand-new", "Brand new"),
            (WINTER, "Ravenfall 0.9.8.3: the winter festival"),
            (HOTFIX, "Ravenfall 0.9.8.1: a quick hotfix"),
        )
        responses[f"/news/{WINTER}"] = FetchError("timeout")
        refresher._fetcher = FakeFetcher(responses)
        with self.assertLogs("bot.ai_help.wiki.dump", "WARNING") as logs:
            res = await refresher.refresh()
        self.assertTrue(res.ok)
        self.assertEqual(res.page_count, 5)
        self.assertEqual(self.winter_md(), before)
        self.assertFalse((self.kb.wiki_dir / "news-brand-new.md").exists())
        warned = "\n".join(logs.output)
        self.assertIn("/news/brand-new", warned)
        self.assertIn(f"/news/{WINTER}", warned)

    async def test_post_dropped_from_the_index_is_removed(self):
        refresher = await self.seed()
        responses = self.responses()
        responses["/news"] = news_index_html((WINTER, "Ravenfall 0.9.8.3: the winter festival"))
        refresher._fetcher = FakeFetcher(responses)
        res = await refresher.refresh()
        self.assertTrue(res.ok)
        self.assertEqual(res.page_count, 4)
        self.assertFalse((self.kb.wiki_dir / f"news-{HOTFIX}.md").exists())


# ---------------------------------------------------------------------------
# WikiStore tests (sectioning, table splitting, aliases, outlines, search, verified_notes)
# ---------------------------------------------------------------------------


class WikiStoreTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "kb"
        self.kb = KBStore(self.root)
        await self.kb.ensure_repo()

        # Build a wiki with one small page (Dungeons) and one large page (Armor) with a big table.
        rows = "".join(
            f"<tr><td>Mage Robe Tier {i}</td><td>Magic {i * 10}</td>"
            f"<td>{i * 5}</td><td>{i} x Linen and Bar crafting materials description padding</td></tr>"
            for i in range(1, 90)
        )
        armor_html = wiki_page_html(
            "Armor",
            "<p>Armor reduces incoming blows.</p>"
            "<h2>Bronze</h2><p>Bronze boots and chest.</p>"
            "<h2>Class gear</h2><p>Role gear trades armor for stats.</p>"
            "<h3>Mage robes</h3><p>For magic users.</p>"
            "<table><thead><tr><th>Item</th><th>Needs</th><th>Armor</th><th>Made from</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>",
            categories=("Equipment",),
        )
        dungeons_html = wiki_page_html(
            "Dungeons",
            "<p>Dungeons are gates from the tower.</p>"
            "<h2>Auto join</h2><p>Auto join costs 5 coins per combat level.</p>",
            categories=("Ravenfall",),
        )
        fetcher = FakeFetcher({
            "/wiki/Special:AllPages": (
                '<ul class="rf-wiki__allpages">'
                '<li><a href="/wiki/Armor">Armor</a></li>'
                '<li class="is-old"><a href="/wiki/Armor">Armour</a></li>'
                '<li><a href="/wiki/Dungeons">Dungeons</a></li>'
                '<li class="is-old"><a href="/wiki/Dungeons">Gates</a></li>'
                "</ul>"
            ),
            "/wiki/Armor": armor_html,
            "/wiki/Dungeons": dungeons_html,
        })
        self.store = WikiStore(self.kb.wiki_dir, kb=self.kb)
        refresher = WikiRefresher(self.kb, self.store, fetcher=fetcher)
        res = await refresher.refresh()
        self.assertTrue(res.ok)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_small_page_whole_and_large_page_outline_and_alias_lookup(self):
        # Alias "Gates" -> small page dungeons returned whole
        gates = await self.store.read("Gates")
        self.assertEqual(gates["slug"], "dungeons")
        self.assertEqual(gates["mode"], "full")
        self.assertIn("Auto join costs 5 coins", gates["content"])

        # Case-insensitive alias "aRmOuR" -> large page armor returns outline
        armour = await self.store.read("aRmOuR")
        self.assertEqual(armour["slug"], "armor")
        self.assertEqual(armour["mode"], "outline")
        sec_ids = [s["id"] for s in armour["sections"]]
        self.assertIn("bronze", sec_ids)
        self.assertIn("class-gear", sec_ids)
        self.assertIn("mage-robes", sec_ids)
        self.assertIn("mage-robes-part-2", sec_ids)

    async def test_oversized_table_section_repeats_header_across_parts(self):
        part1 = await self.store.read("armor", section="mage-robes")
        self.assertEqual(part1["mode"], "section")
        self.assertIn("| Item | Needs | Armor | Made from |", part1["content"])
        self.assertIn("mage-robes-part-2", part1["other_parts"])
        self.assertLessEqual(len(part1["content"]), 6_500)

        part2 = await self.store.read("armor", section="mage-robes-part-2")
        self.assertIn("### Mage robes", part2["content"])
        self.assertIn("| Item | Needs | Armor | Made from |", part2["content"])
        self.assertIn("| --- | --- | --- | --- |", part2["content"])
        self.assertIn("Mage Robe Tier", part2["content"])

    async def test_anchor_links_and_subsections(self):
        auto_join = await self.store.read("dungeons.md#auto-join")
        self.assertEqual(auto_join["slug"], "dungeons")
        self.assertEqual(auto_join["section_id"], "auto-join")
        self.assertEqual(auto_join["url"], "https://www.ravenfall.stream/wiki/Dungeons#auto-join")
        self.assertIn("5 coins per combat level", auto_join["content"])

        class_gear = await self.store.read("armor.md#class-gear")
        self.assertEqual(class_gear["section_id"], "class-gear")
        sub_ids = [s["id"] for s in class_gear["subsections"]]
        self.assertIn("mage-robes", sub_ids)

        with self.assertRaises(WikiError):
            __ = await self.store.read("nonexistent-page")
        with self.assertRaises(WikiError):
            __ = await self.store.read("dungeons", section="no-such-heading")

    async def test_search_weighting_index_and_verified_notes(self):
        # Add a code-verified KB note citing wiki:dungeons.md
        __ = await self.kb.write_note(
            "game/dungeons.md",
            title="Dungeon Auto-Join Cost",
            summary="Code-verified auto-join formula.",
            body="Actual cost is 5 coins per combat level, capped at 2500.",
            sources=["ravennest:src/DungeonTask.cs", "wiki:dungeons.md"],
            updated_by="researcher",
            commit_message="kb: verify dungeons",
        )

        read_res = await self.store.read("dungeons")
        self.assertEqual(len(read_res["verified_notes"]), 1)
        vn = read_res["verified_notes"][0]
        self.assertEqual(vn["path"], "game/dungeons.md")
        self.assertIn("code-verified", vn["priority"])
        self.assertIn("priority over the wiki", vn["priority"])

        hits = await self.store.search("auto join gates")
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0]["slug"], "dungeons")
        self.assertEqual(hits[0]["section"], "Auto join")
        self.assertEqual(hits[0]["url"], "https://www.ravenfall.stream/wiki/Dungeons#auto-join")
        self.assertEqual(len(hits[0]["verified_notes"]), 1)
        self.assertEqual(hits[0]["verified_notes"][0]["path"], "game/dungeons.md")

        index = self.store.index_text()
        self.assertIn("Armor", index)
        self.assertIn("Armour", index)
        self.assertIn("Dungeons", index)
        self.assertLess(len(index), 4_000)


# ---------------------------------------------------------------------------
# Researcher citation rules & Orchestrator tool gating
# ---------------------------------------------------------------------------


class AgentsWikiIntegrationTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.kb = KBStore(self.base / "kb")
        await self.kb.ensure_repo()

        nest = self.base / "RavenNest"
        (nest / "src").mkdir(parents=True)
        __ = (nest / "src" / "Armor.cs").write_text("public const double HealthPerArmor = 0.8;\n", encoding="utf-8")
        self.sandbox = SourceSandbox.from_paths(ravennest=nest)

        fetcher = FakeFetcher({
            "/wiki/Special:AllPages": (
                '<ul class="rf-wiki__allpages">'
                '<li><a href="/wiki/Armor">Armor</a></li>'
                '<li class="is-old"><a href="/wiki/Armor">Armour</a></li>'
                "</ul>"
            ),
            "/wiki/Armor": wiki_page_html("Armor", "<p>Every point of armor adds 0.5 health (outdated).</p>"),
        })
        self.wiki = WikiStore(self.kb.wiki_dir, kb=self.kb)
        refresher = WikiRefresher(self.kb, self.wiki, fetcher=fetcher)
        __ = await refresher.refresh()

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_researcher_refuses_wiki_only_and_accepts_wiki_plus_code(self):
        client = ScriptedClient([
            # Read wiki page -> records wiki:armor.md in session.read_files
            calls(("wiki_read", {"page": "Armour"})),
            # Try to write a wiki-only note -> must be refused with ToolError
            calls((
                "kb_write_note",
                {
                    "path": "game/armor.md",
                    "title": "Armor",
                    "summary": "Armor health bonus.",
                    "body": "Adds 0.5 health per armor.",
                    "sources": ["wiki:armor.md"],
                    "commit_message": "kb: armor from wiki",
                },
            )),
            # Read actual game code
            calls(("src_read", {"repo": "ravennest", "path": "src/Armor.cs"})),
            # Write note citing BOTH code and wiki -> must succeed
            calls((
                "kb_write_note",
                {
                    "path": "game/armor.md",
                    "title": "Armor",
                    "summary": "Armor health bonus (code-verified).",
                    "body": "Each point of armor adds 0.8 health. The wiki is out of date where it says 0.5.",
                    "sources": ["ravennest:src/Armor.cs", "wiki:armor.md"],
                    "commit_message": "kb: verify armor health bonus",
                },
            )),
            text("Each point of armor adds 0.8 health."),
        ])
        researcher = CodeResearcher(client, "big", self.kb, self.sandbox, wiki=self.wiki)
        job = ResearchJob(
            id="j1",
            topic="armor health bonus",
            reason="check exact value",
            existing_note_path=None,
            requesters=[Requester(CTX, "how much health does armor add?")],
            key="armor bonus health",
            created=0.0,
        )
        answer = await researcher.run(job)
        self.assertEqual(answer, "Each point of armor adds 0.8 health.")

        # Request 2 carries the error from the wiki-only kb_write_note call
        wiki_only_result = client.tool_results(2)[0]
        self.assertIn("error", wiki_only_result)
        self.assertIn("Wiki-only", wiki_only_result["error"])

        # Request 4 carries the successful code+wiki kb_write_note result
        code_plus_wiki_result = client.tool_results(4)[0]
        self.assertEqual(code_plus_wiki_result["path"], "game/armor.md")

        # Saved note cites both and is surfaced by WikiStore.read as verified_notes
        saved = await self.kb.read_note("game/armor.md")
        assert saved is not None
        self.assertEqual(saved.sources, ["ravennest:src/Armor.cs", "wiki:armor.md"])
        wiki_res = await self.wiki.read("armor")
        self.assertEqual([v["path"] for v in wiki_res["verified_notes"]], ["game/armor.md"])

    async def test_orchestrator_exposes_wiki_tools_and_index_only_when_configured(self):
        # Without wiki: no wiki tools, no wiki index in prompt
        client_no_wiki = ScriptedClient([text("Hello.")])
        orch_no_wiki = Orchestrator(client_no_wiki, "small", self.kb, wiki=None)
        __ = await orch_no_wiki.ask(CTX, "what is armor?", Transcript(None, "ask"))
        self.assertNotIn("wiki_search", client_no_wiki.requests[0]["tools"])
        self.assertNotIn("wiki_read", client_no_wiki.requests[0]["tools"])
        self.assertNotIn("Ravenfall wiki index:", client_no_wiki.requests[0]["messages"][0]["content"])

        # With wiki: wiki tools present, wiki index and trust rules in prompt, tool call works
        client_wiki = ScriptedClient([
            calls(("wiki_read", {"page": "Armour"})),
            text("The wiki says armor adds health."),
        ])
        orch_wiki = Orchestrator(client_wiki, "small", self.kb, wiki=self.wiki)
        res = await orch_wiki.ask(CTX, "what is armor?", Transcript(None, "ask"))
        self.assertEqual(res.reply, "The wiki says armor adds health.")
        self.assertIn("wiki_search", client_wiki.requests[0]["tools"])
        self.assertIn("wiki_read", client_wiki.requests[0]["tools"])
        sys_prompt = client_wiki.requests[0]["messages"][0]["content"]
        self.assertIn("Ravenfall wiki index:", sys_prompt)
        self.assertIn("code-verified notes ALWAYS win over the wiki", sys_prompt)
        tool_res = client_wiki.tool_results(1)[0]
        self.assertEqual(tool_res["slug"], "armor")


# ---------------------------------------------------------------------------
# Config, AiHelpService and AiHelpCog (!aisync wiki, !aistatus)
# ---------------------------------------------------------------------------


class WikiWiringTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(self.engine) as session:
                try:
                    yield session
                    await session.commit()
                except BaseException:
                    await session.rollback()
                    raise

        self.patch = mock.patch.object(ai_help_cog, "get_async_session", session_factory)
        self.patch.start()

        self.fetcher = FakeFetcher({
            "/wiki/Special:AllPages": (
                '<ul class="rf-wiki__allpages">'
                '<li><a href="/wiki/Armor">Armor</a></li>'
                "</ul>"
            ),
            "/wiki/Armor": wiki_page_html("Armor", "<p>Armor protects you.</p>"),
        })
        self.gctx = GlobalContext()
        self.gctx.twitch_chat = mock.AsyncMock()
        self.client = ScriptedClient({"small": [], "big": []})
        settings = Settings(
            ai_help_enabled=True,
            opencode_go_api_key="key",
            ai_help_orchestrator_model="small",
            ai_help_researcher_model="big",
            ai_help_kb_dir=str(self.base / "kb"),
            ai_help_wiki_enabled=True,
            ai_help_wiki_base_url="https://www.ravenfall.stream",
            ai_help_wiki_sync_interval_minutes=1440,
            ai_help_transcripts_dir=str(self.base / "logs"),
            ai_help_chat_log_enabled=False,
        )
        self.service = AiHelpService(
            settings,
            self.gctx,
            channelbot_root=self.base,
            client=self.client,
            syncer=SourceSyncer([]),
            memory=MemoryStore(session_factory=session_factory),
            wiki_fetcher=self.fetcher,
        )
        self.event_manager = EventManager(self.gctx)
        self.event_manager.add_dispatcher(CommandDispatcher())
        await self.event_manager.add_cog(AiHelpCog, service=self.service)
        self.cog: AiHelpCog = self.event_manager.cogs["AiHelpCog"]

    async def asyncTearDown(self):
        await self.cog.stop()
        self.patch.stop()
        await self.engine.dispose()
        self.tmp.cleanup()

    async def dispatch(self, text_: str, *, user="mod", roles=None) -> list[str]:
        twitch_chat = mock.AsyncMock()
        event = TwitchMessageEvent(
            platform=EventSource.Twitch,
            data=mock.Mock(),
            text=text_,
            id="msg-1",
            author_login=user,
            author_name=user,
            author_id=f"id-{user}",
            author_roles=roles if roles is not None else {UserRole.MODERATOR},
            room_name="town1",
            room_id="100",
            bot_user_login="bot",
            bot_user_name="bot",
            bot_user_id="bot-id",
            bot_twitch=mock.Mock(),
            channel_twitch=None,
            twitch_chat=twitch_chat,
        )
        await self.event_manager.process_event(event)
        await self.cog.wait_idle()
        return [c.args[1] for c in twitch_chat.send_message.call_args_list]

    async def test_settings_wiki_env_defaults_and_overrides(self):
        defaults = Settings.from_env({})
        self.assertFalse(defaults.ai_help_wiki_enabled)
        self.assertEqual(defaults.ai_help_wiki_base_url, "https://www.ravenfall.stream")
        self.assertEqual(defaults.ai_help_wiki_sync_interval_minutes, 1440)

        custom = Settings.from_env({
            "AI_HELP_WIKI_ENABLED": "true",
            "AI_HELP_WIKI_BASE_URL": "https://wiki.example.test/",
            "AI_HELP_WIKI_SYNC_INTERVAL_MINUTES": "720",
        })
        self.assertTrue(custom.ai_help_wiki_enabled)
        self.assertEqual(custom.ai_help_wiki_base_url, "https://wiki.example.test")
        self.assertEqual(custom.ai_help_wiki_sync_interval_minutes, 720)

        # Wiki requires KB to be configured
        no_kb_svc = AiHelpService(
            Settings(ai_help_enabled=True, ai_help_wiki_enabled=True, ai_help_kb_dir="", ai_help_chat_log_enabled=False),
            self.gctx,
            syncer=SourceSyncer([]),
        )
        self.assertIsNone(no_kb_svc.wiki)
        self.assertIsNone(no_kb_svc.wiki_refresher)

    async def test_aisync_wiki_and_aistatus(self):
        # Non-moderator is refused
        viewer_replies = await self.dispatch("!aisync wiki", user="viewer", roles={UserRole.USER})
        self.assertIn("permission", viewer_replies[0].lower())

        # Wait briefly if startup background refresh already ran, then force another refresh
        replies = await self.dispatch("!aisync wiki", user="mod", roles={UserRole.MODERATOR})
        self.assertEqual(len(replies), 2)
        self.assertIn("Syncing Ravenfall wiki", replies[0])
        self.assertIn("wiki:", replies[1])

        status = await self.service.status()
        self.assertIsNotNone(status["wiki"])
        self.assertEqual(status["wiki"]["page_count"], 1)
        self.assertIsNotNone(status["wiki"]["last_commit"])
        self.assertIsNone(status["wiki"]["last_error"])

        status_replies = await self.dispatch("!aistatus", user="mod", roles={UserRole.MODERATOR})
        self.assertIn("wiki 1 pages", status_replies[0])
        self.assertIn(status["wiki"]["last_commit"][:7], status_replies[0])


if __name__ == "__main__":
    unittest.main()
