"""Tests for the bot's push channel to the site (`bot/sitepush.py`) and the `ai.jobs` snapshot."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
import unittest.mock

from async_case import AsyncTestCase

from bot import sitepush
from bot.config import Settings
from bot.sitepush import SitePublisher


class FakeSite:
    """A push listener that records every line, per connection."""

    def __init__(self) -> None:
        self.connections: list[list[dict]] = []
        self.server: asyncio.base_events.Server | None = None
        self.port = 0
        self._writers: list[asyncio.StreamWriter] = []
        self.changed = asyncio.Event()

    async def start(self, port: int = 0) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        lines: list[dict] = []
        self.connections.append(lines)
        self._writers.append(writer)
        try:
            while raw := await reader.readline():
                lines.append(json.loads(raw))
                self.changed.set()
        except (ConnectionError, OSError):
            pass

    async def stop(self) -> None:
        assert self.server is not None
        self.server.close()
        for w in self._writers:
            w.close()
        await self.server.wait_closed()

    def snapshots(self, conn: int = -1) -> list[dict]:
        return [m for m in self.connections[conn] if m["type"] == "snapshot"]

    async def wait_for(self, predicate, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("timed out waiting for the site")
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), min(remaining, 0.1))
            except asyncio.TimeoutError:
                pass


class PublishWithoutConnection(unittest.TestCase):
    def test_publish_never_blocks_and_drops_when_full(self):
        pub = SitePublisher("127.0.0.1", 1, "t", max_pending=3)
        start = time.monotonic()
        results = [pub.publish("topic", str(i), {"n": i}) for i in range(10)]
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(results, [True] * 3 + [False] * 7)
        self.assertEqual(pub.dropped, 7)

    def test_an_update_to_a_waiting_key_replaces_it(self):
        pub = SitePublisher("127.0.0.1", 1, "t", max_pending=1)
        self.assertTrue(pub.publish("topic", "a", 1))
        self.assertTrue(pub.publish("topic", "a", 2))
        self.assertFalse(pub.publish("topic", "b", 1))
        lines = [json.loads(x) for x in pub._take_pending()]
        self.assertEqual([(m["key"], m["payload"]) for m in lines], [("a", 2)])
        self.assertEqual(pub.latest("topic", "a"), 2)

    def test_an_oversized_snapshot_is_dropped(self):
        # The site can't read it, and resending it on every reconnect broke the connection.
        pub = SitePublisher("127.0.0.1", 1, "t")
        with unittest.mock.patch.object(sitepush, "MAX_SNAPSHOT_BYTES", 1000):
            with self.assertLogs("bot.sitepush", "WARNING"):
                self.assertFalse(pub.publish("players.history", "town@3600", {"x": "y" * 1000}))
            self.assertTrue(pub.publish("players.history", "town@600", {"x": "y" * 100}))
        self.assertIsNone(pub.latest("players.history", "town@3600"))
        self.assertEqual(pub.dropped, 1)
        self.assertEqual(len(pub._take_resync()), 1)

    def test_none_removes_the_latest(self):
        pub = SitePublisher("127.0.0.1", 1, "t")
        pub.publish("topic", "a", 1)
        pub.publish("topic", "a", None)
        self.assertIsNone(pub.latest("topic", "a"))
        self.assertEqual(pub._take_resync(), [])

    def test_off_without_a_url_or_token(self):
        self.assertIsNone(sitepush.start_publisher(Settings.from_env({})))
        self.assertIsNone(sitepush.start_publisher(Settings.from_env({"SITE_PUBLIC_URL": "rf.example"})))
        self.assertFalse(sitepush.publish("topic", "a", 1))

    def test_settings(self):
        s = Settings.from_env({"SITE_PUBLIC_URL": " rf.example/ ", "SITE_PORT": "8000", "SITE_PUSH_TOKEN": " x "})
        self.assertEqual(s.site_public_url, "https://rf.example")
        self.assertEqual(s.site_link_base, "https://rf.example")
        self.assertEqual((s.site_port, s.site_push_port, s.site_push_token), (8000, 7301, "x"))
        self.assertEqual(Settings.from_env({"SITE_PUBLIC_URL": "http://a.b"}).site_public_url, "http://a.b")


class PublishToSite(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.site = FakeSite()
        await self.site.start()
        self.pub = SitePublisher("127.0.0.1", self.site.port, "secret", min_backoff=0.05, max_backoff=0.2,
                                 ping_interval=0.2)

    async def asyncTearDown(self) -> None:
        await self.pub.stop()
        if self.site.server is not None and self.site.server.is_serving():
            await self.site.stop()

    async def test_auth_then_snapshots(self):
        self.pub.publish("ai.jobs", "all", {"jobs": []})
        self.pub.start()
        await self.site.wait_for(lambda: self.site.connections and any(
            m["type"] == "synced" for m in self.site.connections[0]))
        first = self.site.connections[0]
        self.assertEqual(first[0], {"type": "auth", "token": "secret", "v": sitepush.PROTOCOL_VERSION})
        self.assertEqual(first[1]["payload"], {"jobs": []})
        self.pub.publish("ai.jobs", "all", {"jobs": [1]})
        await self.site.wait_for(lambda: len(self.site.snapshots(0)) == 2)
        self.assertEqual(self.site.snapshots(0)[-1]["payload"], {"jobs": [1]})

    async def test_pings_when_idle(self):
        self.pub.start()
        await self.site.wait_for(lambda: self.site.connections and any(
            m["type"] == "ping" for m in self.site.connections[0]))

    async def test_reconnects_and_resends_the_latest(self):
        port = self.site.port
        self.pub.start()
        await self.site.wait_for(lambda: self.pub.connected)
        self.pub.publish("ai.jobs", "all", {"v": 1})
        self.pub.publish("other", "k", {"v": 1})
        await self.site.wait_for(lambda: len(self.site.snapshots(0)) == 2)
        await self.site.stop()
        # While the site is down: newer state and a removed key.
        await asyncio.sleep(0.1)
        self.pub.publish("ai.jobs", "all", {"v": 2})
        self.pub.publish("other", "k", None)
        self.site = FakeSite()
        await self.site.start(port)
        await self.site.wait_for(lambda: self.site.connections and any(
            m["type"] == "synced" for m in self.site.connections[0]))
        self.assertEqual(
            [(m["topic"], m["payload"]) for m in self.site.snapshots(0)], [("ai.jobs", {"v": 2})],
        )
        self.assertGreaterEqual(self.pub.connections, 2)

    async def test_site_down_is_harmless(self):
        await self.site.stop()
        self.pub.start()
        for i in range(5):
            self.assertTrue(self.pub.publish("ai.jobs", "all", {"n": i}))
        await asyncio.sleep(0.3)
        self.assertFalse(self.pub.connected)
        self.assertEqual(self.pub.latest("ai.jobs", "all"), {"n": 4})

    async def test_publish_from_another_thread_and_loop(self):
        self.pub.start()
        await self.site.wait_for(lambda: self.pub.connected)

        def other_thread() -> None:
            async def on_other_loop() -> None:
                self.pub.publish("ai.jobs", "all", {"from": "loop"})
            asyncio.run(on_other_loop())
            self.pub.publish("other", "k", {"from": "thread"})

        t = threading.Thread(target=other_thread)
        t.start()
        t.join()
        await self.site.wait_for(lambda: len(self.site.snapshots(0)) == 2)
        self.assertEqual(
            sorted(m["payload"]["from"] for m in self.site.snapshots(0)), ["loop", "thread"],
        )


class DemandListeners(AsyncTestCase):
    def demand(self, pub: SitePublisher, topic: str, *keys: str) -> None:
        pub._receive(json.dumps({"type": "demand", "topic": topic, "keys": list(keys)}).encode())

    async def test_module_listener_hears_the_process_publisher(self):
        heard: list[tuple[str, frozenset[str]]] = []
        remove = sitepush.add_demand_listener(lambda t, k: heard.append((t, k)))
        self.addCleanup(remove)
        self.addCleanup(sitepush.set_publisher, None)

        other = SitePublisher("127.0.0.1", 1, "t")
        self.demand(other, "players", "a")
        self.assertEqual(heard, [], "not the process's publisher")

        # Added before the publisher existed, it hears the one set later.
        pub = SitePublisher("127.0.0.1", 1, "t")
        sitepush.set_publisher(pub)
        self.demand(pub, "players", "a", "b")
        self.demand(pub, "players", "b", "a")  # No change, no call
        self.assertEqual(heard, [("players", frozenset({"a", "b"}))])

        own: list[str] = []
        pub.add_demand_listener(lambda t, k: own.append(t))
        self.demand(pub, "players.history", "a@3600")
        self.assertEqual(own, ["players.history"], "a publisher's own listeners still work")
        self.assertEqual(heard[-1], ("players.history", frozenset({"a@3600"})))

        remove()
        remove()  # Twice is fine
        self.demand(pub, "players")
        self.assertEqual(len(heard), 2)

    async def test_stopping_the_publisher_clears_demand_for_listeners(self):
        heard: list[tuple[str, frozenset[str]]] = []
        self.addCleanup(sitepush.add_demand_listener(lambda t, k: heard.append((t, k))))
        pub = SitePublisher("127.0.0.1", 1, "t")
        sitepush.set_publisher(pub)
        self.addCleanup(sitepush.set_publisher, None)
        self.demand(pub, "players", "a")
        await sitepush.stop_publisher()
        self.assertEqual(heard[-1], ("players", frozenset()))
        self.assertIsNone(sitepush.publisher())

    async def test_a_failing_listener_does_not_stop_the_others(self):
        heard: list[str] = []

        def broken(topic, keys):
            raise ValueError("boom")

        self.addCleanup(sitepush.add_demand_listener(broken))
        self.addCleanup(sitepush.add_demand_listener(lambda t, k: heard.append(t)))
        pub = SitePublisher("127.0.0.1", 1, "t")
        sitepush.set_publisher(pub)
        self.addCleanup(sitepush.set_publisher, None)
        with self.assertLogs("bot.sitepush", "ERROR"):
            self.demand(pub, "players", "a")
        self.assertEqual(heard, ["players"])


class LivePayload(unittest.TestCase):
    def test_jobs_name_their_threads(self):
        from types import SimpleNamespace

        from bot.ai_help.service import AiHelpService

        def requester(parent):
            return SimpleNamespace(parent_session_id=parent)

        jobs = [
            (SimpleNamespace(session_id="res000000001", mode="research", enqueued_at=1.0, started_at=2.0,
                             requesters=[requester("ask000000001")]), 0),
            (SimpleNamespace(session_id="aud000000001", mode="audit", enqueued_at=3.0, started_at=None,
                             requesters=[requester(None)]), 1),
        ]
        service = AiHelpService.__new__(AiHelpService)
        service._sessions_lock = threading.Lock()
        service._session_threads = __import__("collections").OrderedDict()
        service.research_queue = SimpleNamespace(live_jobs=lambda: jobs)
        from bot.ai_help.resumable import ResumableSession, ResumableStore
        service.resumable = ResumableStore(None, 1800, clock=lambda: 1000.0)
        for tid, finished in (("ask000000001", 900.0), ("old000000001", -1000.0)):
            session = ResumableSession.__new__(ResumableSession)
            session.thread_id, session.finished_at = tid, finished
            service.resumable._sessions[tid] = session
        transcript = SimpleNamespace(session_id="ask000000002", header={"thread_id": "ask000000001"})
        session = SimpleNamespace(snapshot_summary=lambda: object())
        service._active_sessions = {("c", "u"): [(session, transcript)]}
        service._remember_thread("ask000000001", "ask000000001")
        payload = service.live_payload()
        self.assertEqual(payload["asks"], [{"session_id": "ask000000002", "thread_id": "ask000000001"}])
        self.assertEqual(payload["jobs"][0]["thread_ids"], ["ask000000001"])
        self.assertEqual(payload["jobs"][0]["position"], 0)
        self.assertEqual(payload["jobs"][1]["thread_ids"], ["aud000000001"])
        self.assertEqual(payload["jobs"][1]["parent_session_ids"], [])
        self.assertEqual(payload["resumable"], {"ask000000001": 2700.0}, "expired threads are left out")
        json.dumps(payload)


class Connected(AsyncTestCase):
    async def test_a_short_break_does_not_count(self):
        site = FakeSite()
        await site.start()
        pub = SitePublisher("127.0.0.1", site.port, "token")
        self.assertFalse(pub.connected_within(1000), "it never was")
        pub.start()
        self.addAsyncCleanup(pub.stop)
        await site.wait_for(lambda: pub.connected)
        self.assertTrue(pub.connected_within(0))
        await site.stop()
        await site.wait_for(lambda: not pub.connected)
        self.assertTrue(pub.connected_within(60))
        pub._lost_at -= 61
        self.assertFalse(pub.connected_within(60))


if __name__ == "__main__":
    unittest.main()
