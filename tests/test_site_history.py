"""The `!aisessions` (`/h/<id>`) and `!aimemories` (`/m/<id>`) pages and their stores."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from async_case import AsyncTestCase
from live_socket import closed, until, ws_messages

from bot.ai_help.history_pages import KEEP_S, LIVE_S, REUSE_S, HistoryStore, _write_json
from bot.ai_help.memory import GLOBAL_SCOPE, MemoryEntry
from bot.ai_help.memory_pages import IDS_FILE, MemoryPages
from tests.test_ai_help_memory import _MemoryDBMixin
from tests.test_site import START, Transcripts, footer, sent
from web.app import Limits, Site, SiteConfig
from web.push import PushStore

ALICE = "a1b2c3d4e5f6"
BOB = "b0b0b0b0b0b0"


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class HistoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.store = HistoryStore(Path(self.tmp.name) / "history", now=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_and_load(self):
        q = self.store.save(user_id="100", login="Alice", start=self.clock.t - 3600, search="  sailing   exp ")
        self.assertRegex(q.id, r"^[0-9a-f]{16}$")
        loaded = self.store.load(q.id)
        self.assertEqual(loaded, q)
        self.assertEqual((loaded.login, loaded.search), ("alice", "sailing exp"))
        self.assertFalse(loaded.everyone)
        self.assertEqual(loaded.live_until, self.clock.t + LIVE_S)
        self.assertTrue(self.store.save(user_id=None, login=None, start=0).everyone)

    def test_same_filter_within_an_hour_reuses_the_link(self):
        q = self.store.save(user_id="100", login="alice", start=self.clock.t - 86400)
        self.clock.t += 60
        self.assertEqual(self.store.save(user_id="100", login="alice", start=self.clock.t - 86400).id, q.id)
        self.assertNotEqual(self.store.save(user_id="100", login="alice", start=q.start - 60).id, q.id,
                            "an earlier start isn't covered by the old page")
        self.assertNotEqual(self.store.save(user_id="100", login="alice", start=q.start, search="x").id, q.id)
        self.assertNotEqual(self.store.save(user_id=None, login=None, start=q.start).id, q.id)
        self.clock.t += REUSE_S
        self.assertNotEqual(self.store.save(user_id="100", login="alice", start=self.clock.t - 86400).id, q.id)

    def test_bad_ids_and_old_filters_are_not_found(self):
        q = self.store.save(user_id=None, login=None, start=0)
        for bad in ("", "../ids", q.id.upper(), q.id[:-1], q.id + "0", None):
            self.assertIsNone(self.store.load(bad), bad)
        self.clock.t += KEEP_S + 1
        self.assertIsNone(self.store.load(q.id))

    def test_cleanup_deletes_old_files(self):
        old = self.store.save(user_id=None, login=None, start=0)
        self.clock.t += KEEP_S - 5
        new = self.store.save(user_id="1", login="x", start=0)
        broken = self.store.path("0" * 16)
        broken.write_text("{", encoding="utf-8")
        os.utime(broken, (time.time() - KEEP_S - 10, time.time() - KEEP_S - 10))
        self.clock.t += 10
        self.assertEqual(self.store.cleanup(), 2, "by when it was made, not the file's time")
        self.assertFalse(self.store.path(old.id).exists())
        self.assertFalse(broken.exists())
        self.assertTrue(self.store.path(new.id).exists())


def entry(i: int, scope: str, kind: str = "always", *, expires: datetime | None = None,
          topic: str = "Topic", content: str = "Content") -> MemoryEntry:
    t = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    return MemoryEntry(i, scope, kind, topic, content, "mod", "mod", t, t, expires)


class MemoryPagesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pages = MemoryPages(Path(self.tmp.name) / "memories")

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_stable_page_per_scope(self):
        town = self.pages.write("chan1", "#Town1", [entry(1, "chan1"), entry(2, GLOBAL_SCOPE, "recall")])
        glob = self.pages.write(GLOBAL_SCOPE, "", [entry(2, GLOBAL_SCOPE, "recall")])
        self.assertNotEqual(town, glob)
        self.assertEqual(self.pages.page_id("chan1"), town)
        self.assertEqual(self.pages.write("chan1", "town1", []), town)
        self.assertEqual(self.pages.scopes(), {"chan1": "town1", GLOBAL_SCOPE: ""})

        page = self.pages.load(glob)
        self.assertTrue(page.is_global)
        self.assertEqual([(e.id, e.kind, e.is_global) for e in page.entries], [(2, "recall", True)])
        self.assertEqual(self.pages.load(town).channel, "town1")

    def test_files_hold_no_scope_ids(self):
        town = self.pages.write("chan1", "town1", [entry(1, "chan1")])
        text = self.pages.path(town).read_text(encoding="utf-8")
        self.assertNotIn("chan1", text)
        self.assertIsNone(self.pages.path(IDS_FILE.removesuffix(".json")), "ids.json has no page id")
        self.assertIsNone(self.pages.load("ids"))

    def test_expired(self):
        now = datetime(2026, 12, 2, tzinfo=UTC)
        town = self.pages.write("chan1", "town1", [entry(1, "chan1", expires=now - timedelta(seconds=1)),
                                                   entry(2, "chan1", expires=now + timedelta(hours=1))])
        a, b = self.pages.load(town).entries
        self.assertTrue(a.expired(now))
        self.assertFalse(b.expired(now))


class MemoryChangeHook(_MemoryDBMixin, AsyncTestCase):
    async def asyncSetUp(self):
        await self._setup_db()
        self.changes = 0

        def changed():
            self.changes += 1

        self.store.on_change = changed

    async def asyncTearDown(self):
        await self._teardown_db()

    async def test_every_change_calls_the_hook(self):
        e = await self.store.save(scope="chan1", kind="always", topic="t", content="c", actor="mod")
        self.assertEqual(self.changes, 1)
        __ = await self.store.update(e.id, allowed_scopes={"chan1"}, actor="mod", content="c2")
        self.assertEqual(self.changes, 2)
        self.assertFalse(await self.store.delete(e.id + 100, allowed_scopes={"chan1"}))
        self.assertEqual(self.changes, 2, "nothing changed")
        self.assertTrue(await self.store.delete(e.id, allowed_scopes={"chan1"}))
        self.assertEqual(self.changes, 3)

    async def test_a_failing_hook_doesnt_fail_the_change(self):
        def broken():
            raise RuntimeError("boom")

        self.store.on_change = broken
        with self.assertLogs("bot.ai_help.memory", "WARNING"):
            e = await self.store.save(scope="chan1", kind="always", topic="t", content="c", actor="mod")
        self.assertIsNotNone(e.id)


class PagesCase(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.t = Transcripts(root / "transcripts")
        (root / "transcripts").mkdir()
        self.docs = root / "documents"
        self.docs.mkdir()
        self.store = PushStore()
        self.site = Site(SiteConfig(str(root / "transcripts"), 30, docs_dir=str(self.docs)), self.store,
                         limits=Limits(), index_refresh_s=0.05, keepalive_s=0.3)
        self.client = TestClient(TestServer(self.site.app()))
        await self.client.start_server()
        self.history = HistoryStore(self.docs / "history")

        self.t.write("ask", ALICE, START, {"question": "how does sailing exp work?", "thread_id": ALICE},
                     [sent(2, "[AI] Sailing gives 25 × level per tick.")], footer(START, 3))
        bob_start = START + timedelta(seconds=30)
        self.t.write("ask", BOB, bob_start, {"question": "where are dragon scales?", "thread_id": BOB,
                                             "caller": "bob", "caller_user_id": "200", "channel": "town2"},
                     [sent(2, "[AI] From the dragon raid <b>boss</b>.", bob_start)], footer(bob_start, 3))
        self.store.begin_sync()
        self.store.put("ai.jobs", "all", {"asks": [], "jobs": [], "resumable": {}})
        self.store.synced()
        await asyncio.to_thread(self.site.index.refresh)

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def events(self, ws, until: str, timeout: float = 5.0) -> list[tuple[str, dict]]:
        return await ws_messages(ws, until=until, timeout=timeout)


class HistoryPages(PagesCase):
    async def test_not_found(self):
        q = self.history.save(user_id=None, login=None, start=0)
        for path in ("/h/" + q.id.upper(), "/h/" + q.id[:-1], "/h/ffffffffffffffff", "/h/ffffffffffffffff/events",
                     "/h/..%2Fids"):
            self.assertEqual((await self.client.get(path)).status, 404, path)

    async def test_everyone(self):
        q = self.history.save(user_id=None, login=None, start=START.timestamp() - 60)
        resp = await self.client.get(f"/h/{q.id}")
        self.assertEqual(resp.status, 200)
        page = await resp.text()
        self.assertIn("Everyone&#x27;s !ask conversations", page)
        self.assertIn("2 conversations since", page)
        self.assertIn(f'href="/s/{ALICE}"', page)
        self.assertIn(f'href="/s/{BOB}"', page)
        self.assertIn("From the dragon raid &lt;b&gt;boss&lt;/b&gt;.", page, "chat text is escaped")
        self.assertNotIn("[AI]", page)
        self.assertLess(page.index(BOB), page.index(ALICE), "newest first")
        self.assertIn('data-live="1"', page)

    async def test_one_user_and_search(self):
        q = self.history.save(user_id="200", login="bob", start=START.timestamp() - 60)
        page = await (await self.client.get(f"/h/{q.id}")).text()
        self.assertIn("bob&#x27;s !ask conversations", page)
        self.assertNotIn(ALICE, page)
        q = self.history.save(user_id=None, login=None, start=START.timestamp() - 60, search="sailing")
        page = await (await self.client.get(f"/h/{q.id}")).text()
        self.assertIn(ALICE, page)
        self.assertNotIn(BOB, page)
        self.assertIn("<mark>sailing</mark>", page)

    async def test_new_conversations_stream_in(self):
        q = self.history.save(user_id=None, login=None, start=START.timestamp() - 60)
        resp = await self.client.ws_connect(f"/h/{q.id}/events")
        first = await self.events(resp, "state")
        self.assertEqual(first[-1][0], "state")
        self.assertEqual(len([k for k in first[-1][1]["order"] if k.startswith("c-")]), 2)
        new_start = datetime.now(UTC).replace(microsecond=0)
        self.t.write("ask", "c0c0c0c0c0c0", new_start, {"question": "is the dungeon up?", "thread_id": "c0c0c0c0c0c0",
                                                         "caller": "carol", "caller_user_id": "300"},
                     [sent(1, "[AI] Yes.", new_start)], footer(new_start, 2))
        got = await self.events(resp, "items", timeout=10)
        name, data = got[-1]
        self.assertEqual(name, "items")
        self.assertIn("c-c0c0c0c0c0c0", data["order"])
        self.assertIn("c-c0c0c0c0c0c0", data["html"])
        self.assertNotIn(f"c-{ALICE}", data["html"], "only changed cards are sent")
        self.assertEqual(self.site.limits.live, {"127.0.0.1": 1})
        await resp.close()
        await until(lambda: not self.site.limits.live)
        self.assertEqual(self.site.hub.watchers[f"h:{q.id}"].subscribers, set())

    async def test_after_a_day_it_is_a_snapshot(self):
        q = self.history.save(user_id=None, login=None, start=START.timestamp() - 60)
        data = q.to_json()
        data["created"] = time.time() - LIVE_S - 10
        _write_json(self.history.path(q.id), data)
        page = await (await self.client.get(f"/h/{q.id}")).text()
        self.assertIn('data-live="0"', page)
        self.assertIn("[snapshot]", page)
        resp = await self.client.ws_connect(f"/h/{q.id}/events")
        names = [n for n, _ in await self.events(resp, "done")]
        self.assertEqual(names, ["state", "done"])
        self.assertEqual(await closed(resp), 1000)
        await until(lambda: not self.site.limits.live)

    async def test_live_socket_refusals(self):
        q = self.history.save(user_id=None, login=None, start=START.timestamp() - 60)
        self.assertEqual((await self.client.get(f"/h/{q.id}/events")).status, 426)
        ws = await self.client.ws_connect("/h/ffffffffffffffff/events")
        self.assertEqual(await closed(ws), 4404)
        with self.assertRaises(aiohttp.WSServerHandshakeError) as cm:
            await self.client.ws_connect(f"/h/{q.id}/events", origin="https://evil.example")
        self.assertEqual(cm.exception.status, 403)
        self.assertEqual(self.site.limits.live, {})

    async def test_a_silent_viewer_is_closed(self):
        self.site.keepalive_s = 0.1
        self.site.pong_timeout_s = 0.4
        self.site.close_timeout_s = 0.1
        q = self.history.save(user_id=None, login=None, start=START.timestamp() - 60)
        ws = await self.client.ws_connect(f"/h/{q.id}/events")
        await self.events(ws, "state")
        watcher = self.site.hub.watchers[f"h:{q.id}"]
        self.assertEqual(len(watcher.subscribers), 1)
        await until(lambda: not self.site.limits.live, timeout=3)
        self.assertEqual(watcher.subscribers, set())


class MemoryPagesRoute(PagesCase):
    async def test_page(self):
        pages = MemoryPages(self.docs / "memories")
        now = datetime.now(UTC)
        page_id = pages.write("chan1", "town1", [
            entry(3, "chan1", topic="Stream <schedule>", content="Tue/Thu"),
            entry(4, "chan1", "recall", topic="Gone", expires=now - timedelta(minutes=1)),
            entry(5, GLOBAL_SCOPE, "recall", topic="Update day"),
        ])
        resp = await self.client.get(f"/m/{page_id}")
        self.assertEqual(resp.status, 200)
        page = await resp.text()
        self.assertIn("#town1", page)
        self.assertIn("Stream &lt;schedule&gt;", page)
        self.assertIn('id="m3"', page)
        self.assertIn('id="m5"', page)
        self.assertNotIn("Gone", page, "expired memories are left out")
        self.assertIn("Every channel", page)
        self.assertNotIn("chan1", page)
        self.assertNotIn("style=", page, "the CSP blocks inline styles")

        pages.write("chan1", "town1", [entry(6, "chan1", topic="Fresh")])
        page = await (await self.client.get(f"/m/{page_id}")).text()
        self.assertIn("Fresh", page, "a reload shows the latest")
        self.assertNotIn("Stream", page)

    async def test_not_found(self):
        pages = MemoryPages(self.docs / "memories")
        pages.write("chan1", "town1", [])
        for path in ("/m/ids", "/m/ids.json", "/m/ffffffffffffffff", "/m/..%2Fmemories%2Fids"):
            self.assertEqual((await self.client.get(path)).status, 404, path)


if __name__ == "__main__":
    unittest.main()
