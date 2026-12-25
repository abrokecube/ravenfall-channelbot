"""Tests for the public site (`web/`): ids, the index, the page, live updates, the push listener and the limits."""

from __future__ import annotations

import asyncio
import html
import json
import re
import tempfile
import time
import unittest
import unittest.mock
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from async_case import AsyncTestCase
from live_socket import closed, until, ws_messages

from bot.ai_help.chat_transcript import build_conversations, parse_session_file, render_single
from bot.sitepush import SitePublisher
from tests.test_channel_bugfixes import set_env
from web.app import Limits, Site, SiteConfig
from web.livesocket import RESYNC, TIMED_OUT
from web.index import TranscriptIndex
from web import push as web_push
from web.push import PushListener, PushStore

ASK = "a1b2c3d4e5f6"
ASK2 = "0a1b2c3d4e5f"
RES = "bbbbbbbbbbbb"
AUDIT = "cccccccccccc"
START = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)


def iso(dt: datetime) -> str:
    return dt.isoformat()


class Transcripts:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, trigger: str, session_id: str, started: datetime) -> Path:
        day = self.root / started.strftime("%Y-%m-%d")
        day.mkdir(parents=True, exist_ok=True)
        return day / f"{started.strftime('%H%M%S')}_{trigger}_{session_id}.jsonl"

    def write(self, trigger: str, session_id: str, started: datetime, header: dict, events: list[dict],
              footer: dict | None = None) -> Path:
        path = self.path(trigger, session_id, started)
        records = [{
            "kind": "header", "session_id": session_id, "trigger": trigger, "started_at": iso(started),
            "channel": "town1", "channel_id": "chan1", "caller": "alice", "caller_user_id": "100", **header,
        }, *events]
        if footer is not None:
            records.append({"kind": "footer", **footer})
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return path

    @staticmethod
    def append(path: Path, *records: dict) -> None:
        with path.open("a", encoding="utf-8") as f:
            f.write("".join(json.dumps(r) + "\n" for r in records))


def sent(t: float, text: str, started: datetime = START, **extra) -> dict:
    return {"t": t, "kind": "chat_sent", "text": text, "at": iso(started + timedelta(seconds=t)), **extra}


def footer(started: datetime, seconds: float) -> dict:
    return {"finished_at": iso(started + timedelta(seconds=seconds)), "duration_s": seconds, "outcome": "answered",
            "final_reply": "done"}


class Index(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Transcripts(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_threads_across_days(self):
        yesterday = START - timedelta(days=1)
        self.t.write("ask", ASK, yesterday, {"question": "q1", "thread_id": ASK, "turn": 1}, [], footer(yesterday, 3))
        self.t.write("ask", ASK2, START, {"question": "q2", "thread_id": ASK, "turn": 2}, [])
        self.t.write("research", RES, START, {"question": "r", "parent_session_id": ASK2}, [])
        self.t.write("audit", AUDIT, START, {"question": "a"}, [])
        self.t.write("data", "dddddddddddd", START, {"question": "d", "parent_session_id": ASK2}, [])
        index = TranscriptIndex(self.tmp.name)
        self.assertTrue(index.refresh())
        self.assertEqual(len(index.files_for(ASK)), 4)
        self.assertEqual(len(index.files_for(AUDIT)), 1)
        self.assertFalse(index.known(ASK2), "a later turn's session id isn't a link")
        self.assertFalse(index.refresh(), "nothing changed")

    def test_new_and_deleted_files(self):
        index = TranscriptIndex(self.tmp.name)
        index.refresh()
        self.assertFalse(index.known(ASK))
        self.t.write("ask", ASK, START, {"question": "q", "thread_id": ASK}, [])
        self.assertTrue(index.refresh())
        self.assertTrue(index.known(ASK))
        import shutil
        shutil.rmtree(Path(self.tmp.name) / START.strftime("%Y-%m-%d"))
        self.assertTrue(index.refresh())
        self.assertFalse(index.known(ASK))

    def test_half_written_header_is_read_later(self):
        path = self.t.path("ask", ASK, START)
        path.write_text('{"kind": "header", "session_id"', encoding="utf-8")
        index = TranscriptIndex(self.tmp.name)
        index.refresh()
        self.assertFalse(index.known(ASK))
        path.write_text(json.dumps({"kind": "header", "session_id": ASK, "trigger": "ask",
                                    "started_at": iso(START), "thread_id": ASK}) + "\n", encoding="utf-8")
        index.refresh()
        self.assertTrue(index.known(ASK))


class SiteCase(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Transcripts(Path(self.tmp.name))
        self.store = PushStore()
        self.limits = Limits()
        self.site = Site(SiteConfig(self.tmp.name, 30), self.store, limits=self.limits, index_refresh_s=0.05,
                         keepalive_s=0.3)
        self.client = TestClient(TestServer(self.site.app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        # A read in a worker thread outlives its cancelled task, and Windows can't delete an open file
        await asyncio.get_running_loop().shutdown_default_executor()
        self.tmp.cleanup()

    def live(self, asks=(), jobs=(), resumable=None):
        self.store.begin_sync()
        self.store.put("ai.jobs", "all", {"asks": list(asks), "jobs": list(jobs), "resumable": resumable or {}})
        self.store.synced()

    async def refreshed(self):
        await asyncio.to_thread(self.site.index.refresh)

    async def events(self, ws, until: str, timeout: float = 5.0) -> list[tuple[str, dict]]:
        return await ws_messages(ws, until=until, timeout=timeout)


class Pages(SiteCase):
    async def test_rejected_ids(self):
        self.t.write("ask", ASK, START, {"question": "q", "thread_id": ASK}, [], footer(START, 2))
        await self.refreshed()
        for path in ("/s/A1B2C3D4E5F6", "/s/a1b2c3d4e5f", "/s/a1b2c3d4e5f60", "/s/..%2F..%2Fpid",
                     "/s/ffffffffffff", "/s/ffffffffffff/events", "/nope", "/s/" + ASK + "x"):
            resp = await self.client.get(path)
            self.assertEqual(resp.status, 404, path)
        resp = await self.client.get("/s/" + ASK)
        self.assertEqual(resp.status, 200)
        self.assertIn("no-referrer", resp.headers["Referrer-Policy"])

    async def test_not_found_page_says_how_long_they_are_kept(self):
        resp = await self.client.get("/s/ffffffffffff")
        self.assertIn("kept for 30 days", await resp.text())

    async def test_page_matches_the_paste(self):
        path = self.t.write(
            "ask", ASK, START, {"question": "how does *sailing* work? <b>", "thread_id": ASK},
            [
                {"t": 1.0, "kind": "tool_call", "agent": "orchestrator", "tool": "kb_search",
                 "arguments": {"query": "sailing", "secret_arg": "hidden-value"}, "duration_s": 0.5,
                 "result": "private-result"},
                sent(2.0, "[AI] It's level x 25 https://example.com/x"),
            ],
            footer(START, 3),
        )
        await self.refreshed()
        resp = await self.client.get("/s/" + ASK)
        page = await resp.text()
        conv = build_conversations([parse_session_file(path)])[0]
        title, _markdown = render_single(conv, time.time())
        self.assertIn(html.escape(title), page)
        # The same lines as the paste, in order, and nothing else.
        body = page.split('id="conv-lines">')[1].split("\n</ol>")[0]
        self.assertEqual(body.count('<li class="msg'), len(conv.lines))
        pos = 0
        for line in conv.lines:
            text = html.escape(line.text.split(" https://")[0], quote=False)
            found = body.find(text, pos)
            self.assertGreaterEqual(found, 0, text)
            pos = found
        self.assertIn('<a href="https://example.com/x"', page)
        self.assertNotIn("hidden-value", page)
        self.assertNotIn("private-result", page)
        self.assertNotIn("<b>", page.split("<body>")[1])
        self.assertIn("[finished]", page)
        self.assertNotIn("live.js", page, "a finished page needs no script")

    async def test_finished_render_is_cached(self):
        self.t.write("ask", ASK, START, {"question": "q", "thread_id": ASK}, [], footer(START, 2))
        self.live()
        await self.refreshed()
        await self.client.get("/s/" + ASK)
        with unittest.mock.patch("web.app.build_view", side_effect=AssertionError("rebuilt")):
            resp = await self.client.get("/s/" + ASK)
        self.assertEqual(resp.status, 200)

    async def test_queued_audit_without_a_transcript(self):
        self.live(jobs=[{"session_id": AUDIT, "thread_ids": [AUDIT], "parent_session_ids": [], "mode": "audit",
                         "position": 2, "enqueued_at": time.time(), "started_at": None}])
        resp = await self.client.get("/s/" + AUDIT)
        self.assertEqual(resp.status, 200)
        self.assertIn("audit queued, 2nd", await resp.text())

    async def test_static_and_methods(self):
        self.assertEqual((await self.client.get("/static/site.css")).status, 200)
        self.assertEqual((await self.client.get("/favicon.ico")).status, 200)
        self.assertEqual((await self.client.post("/s/" + ASK)).status, 405)
        resp = await self.client.get("/", data=b"x" * 10)
        self.assertEqual(resp.status, 413)

    async def test_home_page_towns_and_help(self):
        resp = await self.client.get("/")
        self.assertEqual(resp.status, 200)
        body = await resp.text()
        self.assertIn("No towns connected yet.", body)
        self.assertIn('href="/help"', body)
        self.assertNotIn('href="/help/all"', body)
        self.assertNotIn("style=", body)

        self.store.begin_sync()
        self.store.put("players.towns", "all", ["BorkedCube", "abrokecube", "../bad", "a<b>c"])
        self.store.synced()

        resp = await self.client.get("/")
        self.assertEqual(resp.status, 200)
        body = await resp.text()
        self.assertNotIn("No towns connected yet.", body)
        self.assertLess(body.index('href="/p/abrokecube"'), body.index('href="/p/borkedcube"'))
        self.assertIn('href="https://twitch.tv/abrokecube"', body)
        self.assertIn('href="https://twitch.tv/borkedcube"', body)
        self.assertNotIn("../bad", body)
        self.assertNotIn("a<b>c", body)

        # Towns stay listed after the bot disconnects.
        self.store.disconnected()
        body = await (await self.client.get("/")).text()
        self.assertIn('href="/p/abrokecube"', body)
        self.assertIn('href="https://twitch.tv/abrokecube"', body)

    async def test_home_page_links_each_towns_platforms(self):
        self.store.begin_sync()
        self.store.put("players.towns", "all", ["both", "kicked", "twitched"])
        self.store.put("players.towns", "platforms",
                       {"both": ["twitch", "kick"], "kicked": ["kick", "a<b>c"], "twitched": ["twitch"]})
        self.store.synced()
        for state in ("connected", "disconnected"):
            with self.subTest(state):
                body = await (await self.client.get("/")).text()
                links = re.findall(r'href="(https://(?:twitch\.tv|kick\.com)/[^"]*)"', body)
                self.assertEqual(links, ["https://twitch.tv/both", "https://kick.com/both",
                                         "https://kick.com/kicked", "https://twitch.tv/twitched"])
                self.assertNotIn("a<b>c", body)
            self.store.disconnected()


class Live(SiteCase):
    async def test_follows_a_growing_transcript(self):
        path = self.t.write("ask", ASK, START, {"question": "how?", "thread_id": ASK}, [sent(1.0, "[AI] Thinking...")])
        self.live(asks=[{"session_id": ASK, "thread_id": ASK}])
        await self.refreshed()
        set_env(self, SITE_PUBLIC_URL="https://rf.example")
        page = await (await self.client.get("/s/" + ASK)).text()
        self.assertIn("live.js", page)
        self.assertNotIn("Live:", page, "the page doesn't link to itself")
        self.assertIn("[live]", page)
        resp = await self.client.ws_connect(f"/s/{ASK}/events")
        state = await self.events(resp, "state")
        self.assertEqual(state[-1][1]["lines"].__len__(), 1)
        self.assertTrue(state[-1][1]["live"])

        Transcripts.append(path, sent(3.0, "[AI] Checking the code."))
        got = await self.events(resp, "lines")
        self.assertIn("Checking the code.", got[-1][1]["html"][-1])
        self.assertEqual(got[-1][1]["from"], 1)

        # A second viewer shares the watcher.
        resp2 = await self.client.ws_connect(f"/s/{ASK}/events")
        await self.events(resp2, "state")
        self.assertEqual(len(self.site.hub.watchers), 1)

        Transcripts.append(path, {"kind": "footer", **footer(START, 4)})
        self.live()
        got = await self.events(resp, "done")
        self.assertEqual(got[-1][0], "done")
        await self.events(resp2, "done")
        self.assertEqual(await closed(resp), 1000, "the socket closes")
        self.assertEqual(await closed(resp2), 1000)
        await until(lambda: not self.limits.live)

    async def test_queue_position_and_keepalive(self):
        self.t.write("ask", ASK, START, {"question": "how?", "thread_id": ASK}, [], footer(START, 2))
        job = {"session_id": RES, "thread_ids": [ASK], "parent_session_ids": [ASK], "mode": "research",
               "position": 2, "enqueued_at": time.time() - 5, "started_at": None}
        self.live(jobs=[job])
        await self.refreshed()
        resp = await self.client.ws_connect(f"/s/{ASK}/events")
        state = await self.events(resp, "state")
        self.assertIn("code check queued, 2nd", state[-1][1]["status"])
        got = await ws_messages(resp, until="ping", pings=True, timeout=3)
        self.assertEqual(got[-1], ("ping", {}))
        await resp.send_json({"type": "pong"})
        self.live(jobs=[{**job, "position": 1}])
        got = await self.events(resp, "status")
        self.assertIn("1st", got[-1][1]["status"])
        self.store.disconnected()
        got = await self.events(resp, "status")
        self.assertFalse(got[-1][1]["known"])
        self.assertNotIn("1st", got[-1][1]["status"], "no stale positions")

    async def test_follow_up_turns_show_up_on_the_same_page(self):
        self.t.write("ask", ASK, START, {"question": "first?", "thread_id": ASK, "turn": 1},
                     [sent(1.0, "[AI] First answer.")], footer(START, 2))
        self.live(resumable={ASK: time.time() + 1500})
        await self.refreshed()
        page = await (await self.client.get("/s/" + ASK)).text()
        self.assertIn("live.js", page, "a resumable conversation keeps listening")
        self.assertIn("[finished]", page)
        self.assertIn("follow-ups will appear here for another 2", page)
        resp = await self.client.ws_connect(f"/s/{ASK}/events")
        state = await self.events(resp, "state")
        self.assertTrue(state[-1][1]["waiting"])
        self.assertFalse(state[-1][1]["live"])

        # The follow-up: a new turn of the same thread, in its own file.
        later = START + timedelta(minutes=2)
        path = self.t.write("ask", ASK2, later, {"question": "and then?", "thread_id": ASK, "turn": 2}, [])
        self.live(asks=[{"session_id": ASK2, "thread_id": ASK}])
        # The bot may name the turn before the site has indexed its file: it's live at once...
        got = await self.events(resp, "status")
        self.assertTrue(got[-1][1]["live"])
        # ...and its lines follow.
        got = await self.events(resp, "lines")
        self.assertIn("and then?", got[-1][1]["html"][-1])

        Transcripts.append(path, sent(1.0, "[AI] Second answer.", later), {"kind": "footer", **footer(later, 2)})
        self.live(resumable={ASK: time.time() + 1800})
        got: list[tuple[str, dict]] = []
        while not (got and got[-1][1]["waiting"]):
            got += await self.events(resp, "status")
        self.assertTrue(any("Second answer." in h for n, d in got if n == "lines" for h in d["html"]), got)

        # The window closes: the stream ends.
        self.live()
        await self.events(resp, "done")
        self.assertEqual(await closed(resp), 1000)
        self.assertIsNotNone(self.site.renders.get(ASK, self.site.index, self.site.hub.parse_cache))

    async def test_finished_conversation_closes_at_once(self):
        self.t.write("ask", ASK, START, {"question": "q", "thread_id": ASK}, [], footer(START, 2))
        self.live()
        await self.refreshed()
        resp = await self.client.ws_connect(f"/s/{ASK}/events")
        got = await self.events(resp, "done")
        self.assertEqual([n for n, _ in got], ["state", "done"])
        self.assertEqual(await closed(resp), 1000)
        # Now it's cached: the next viewer gets it without a connection slot.
        self.limits.live_per_ip = 0
        resp = await self.client.ws_connect(f"/s/{ASK}/events")
        self.assertEqual([n for n, _ in await self.events(resp, "done")], ["state", "done"])
        self.assertEqual(await closed(resp), 1000)


class Limited(SiteCase):
    async def following(self):
        self.t.write("ask", ASK, START, {"question": "q", "thread_id": ASK}, [])
        self.live(asks=[{"session_id": ASK, "thread_id": ASK}])
        await self.refreshed()

    async def open(self, ip: str):
        ws = await self.client.ws_connect(f"/s/{ASK}/events", headers={"CF-Connecting-IP": ip})
        got = await ws_messages(ws, count=1)
        return ws, got

    async def test_connection_caps(self):
        self.assertEqual(Limits().live_per_ip, 12)
        self.limits.live_per_ip = 2
        await self.following()
        a, got_a = await self.open("1.2.3.4")
        b, got_b = await self.open("1.2.3.4")
        self.assertEqual((got_a[0][0], got_b[0][0]), ("state", "state"))
        c, got_c = await self.open("1.2.3.4")
        self.assertEqual(got_c, [], "the third is refused")
        self.assertEqual(c.close_code, 4429, "with a code the page reads as for good")
        other, got = await self.open("5.6.7.8")
        self.assertEqual(got[0][0], "state")
        self.limits.live_total = 3
        d, got_d = await self.open("9.9.9.9")
        self.assertEqual((got_d, d.close_code), ([], 4429))
        await a.close()
        await until(lambda: self.limits.live.get("1.2.3.4") == 1)
        e, got = await self.open("1.2.3.4")
        self.assertEqual(got[0][0], "state", "a closed socket frees its slot")
        for ws in (b, other, e):
            await ws.close()
        await until(lambda: not self.limits.live)

    async def test_plain_requests_are_refused(self):
        self.limits.live_per_ip = 1
        await self.following()
        resp = await self.client.get(f"/s/{ASK}/events")
        self.assertEqual(resp.status, 426)
        self.assertEqual((await self.client.get("/s/ffffffffffff/events")).status, 404)
        self.assertEqual(self.limits.live, {}, "no slot taken")
        a, _ = await self.open("127.0.0.1")
        resp = await self.client.get(f"/s/{ASK}/events")
        self.assertEqual(resp.status, 426)
        await a.close()

    async def test_unknown_thread_closes_for_good(self):
        ws = await self.client.ws_connect("/s/ffffffffffff/events")
        self.assertEqual(await closed(ws), 4404)
        self.assertEqual(self.limits.live, {})

    async def test_origin(self):
        await self.following()
        own = f"http://{self.client.host}:{self.client.port}"
        ws = await self.client.ws_connect(f"/s/{ASK}/events", origin=own)
        self.assertEqual((await ws_messages(ws, count=1))[0][0], "state")
        await ws.close()
        self.site.site_host = "rf.example"
        ws = await self.client.ws_connect(f"/s/{ASK}/events", origin="https://rf.example")
        self.assertEqual((await ws_messages(ws, count=1))[0][0], "state")
        await ws.close()
        for origin in ("https://evil.example", "null", "https://rf.example.evil.example"):
            with self.assertRaises(aiohttp.WSServerHandshakeError) as cm:
                await self.client.ws_connect(f"/s/{ASK}/events", origin=origin)
            self.assertEqual(cm.exception.status, 403, origin)
        await until(lambda: not self.limits.live)

    async def test_big_messages_close_the_socket(self):
        await self.following()
        ws, _ = await self.open("1.1.1.1")
        await ws.send_str(json.dumps({"type": "x", "pad": "a" * 2000}))
        self.assertEqual(await closed(ws), 1009)
        await until(lambda: not self.limits.live)
        self.assertEqual(self.site.hub.watchers[ASK].subscribers, set())

    async def test_a_silent_viewer_is_closed(self):
        self.site.keepalive_s = 0.1
        self.site.pong_timeout_s = 0.5
        self.site.close_timeout_s = 0.1
        await self.following()
        quiet, _ = await self.open("1.1.1.1")
        talking, _ = await self.open("2.2.2.2")
        watcher = self.site.hub.watchers[ASK]
        self.assertEqual(len(watcher.subscribers), 2)
        # The quiet one never reads, so never answers the pings; the other does.
        answering = asyncio.create_task(ws_messages(talking, timeout=30))
        try:
            await until(lambda: self.limits.live == {"2.2.2.2": 1}, timeout=3)
            self.assertEqual(len(watcher.subscribers), 1, "the quiet viewer is unsubscribed")
            await asyncio.sleep(0.8)
            self.assertEqual(self.limits.live, {"2.2.2.2": 1}, "a viewer that answers stays")
        finally:
            answering.cancel()
        msg = await quiet.receive(timeout=1)
        # The pings it never read, then the close.
        while msg.type == aiohttp.WSMsgType.TEXT:
            msg = await quiet.receive(timeout=1)
        self.assertEqual((msg.type, msg.data), (aiohttp.WSMsgType.CLOSE, TIMED_OUT))
        await talking.close()

    async def test_a_viewer_that_falls_behind_reconnects(self):
        await self.following()
        ws, _ = await self.open("1.1.1.1")
        watcher = self.site.hub.watchers[ASK]
        q = next(iter(watcher.subscribers))
        watcher._broadcast([("status", {"status": str(i)}) for i in range(q.maxsize + 1)])
        self.assertEqual(await closed(ws), RESYNC)
        await until(lambda: not self.limits.live)

    async def test_request_rate(self):
        self.limits.per_minute = 3
        statuses = [(await self.client.get("/", headers={"CF-Connecting-IP": "1.1.1.1"})).status for _ in range(4)]
        self.assertEqual(statuses, [200, 200, 200, 429])
        self.assertEqual((await self.client.get("/", headers={"CF-Connecting-IP": "2.2.2.2"})).status, 200)


class PushChannel(AsyncTestCase):
    async def test_token_sync_and_disconnect(self):
        store = PushStore()
        changes: list[str] = []
        store.subscribe(changes.append)
        listener = PushListener(store, "secret", 0)
        await listener.start()
        try:
            bad = SitePublisher("127.0.0.1", listener.port, "wrong", min_backoff=0.05, max_backoff=0.1)
            bad.publish("ai.jobs", "all", {"jobs": [1]})
            bad.start()
            await asyncio.sleep(0.3)
            self.assertFalse(store.live)
            self.assertIsNone(store.get("ai.jobs", "all"))
            await bad.stop()

            pub = SitePublisher("127.0.0.1", listener.port, "secret", min_backoff=0.05, max_backoff=0.1)
            pub.publish("ai.jobs", "all", {"jobs": [1]})
            pub.start()
            for _ in range(100):
                if store.live:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(store.get("ai.jobs", "all"), {"jobs": [1]})
            pub.publish("ai.jobs", "all", {"jobs": [2]})
            for _ in range(100):
                if store.get("ai.jobs", "all") == {"jobs": [2]}:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(store.get("ai.jobs", "all"), {"jobs": [2]})
            await pub.stop()
            for _ in range(100):
                if not store.live:
                    break
                await asyncio.sleep(0.02)
            self.assertFalse(store.live)
            self.assertIsNone(store.get("ai.jobs", "all"), "unknown, not stale")
            self.assertIn("*", changes)
        finally:
            await listener.stop()

    async def test_large_lines_and_overruns(self):
        store = PushStore()
        listener = PushListener(store, "secret", 0)
        await listener.start()
        pub = SitePublisher("127.0.0.1", listener.port, "secret", min_backoff=0.05, max_backoff=0.1)
        try:
            big = {"rows": "x" * (2 << 20)}  # Over the old 1 MiB limit
            pub.publish("players.history", "town@3600", big)
            pub.start()
            for _ in range(200):
                if store.get("players.history", "town@3600") is not None:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(store.get("players.history", "town@3600"), big)
        finally:
            await pub.stop()
            await listener.stop()

        with unittest.mock.patch.object(web_push, "MAX_LINE_BYTES", 4096):
            listener = PushListener(PushStore(), "secret", 0)
            await listener.start()
        pub = SitePublisher("127.0.0.1", listener.port, "secret", min_backoff=5, max_backoff=5)
        try:
            pub.publish("players.history", "town@3600", {"rows": "x" * 8192})
            with self.assertLogs("web.push", "WARNING") as logs:
                pub.start()
                for _ in range(200):
                    if any("over 4096 bytes" in r for r in logs.output):
                        break
                    await asyncio.sleep(0.02)
            self.assertTrue(any("over 4096 bytes" in r for r in logs.output), logs.output)
        finally:
            await pub.stop()
            await listener.stop()


if __name__ == "__main__":
    unittest.main()
