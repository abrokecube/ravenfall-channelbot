"""Kick's events from the site's webhook to the bot (web/kick.py, web/push.py, bot/sitepush.py)."""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from bot import sitepush
from bot.config import Settings
from bot.kick.api import KickUnavailable
from bot.sitepush import SitePublisher
from tests.async_case import AsyncTestCase
from tests.fake_kick import until
from web import push
from web.app import Limits, Site, SiteConfig
from web.kick import MAX_BAD_PER_MINUTE, MAX_BODY_BYTES, KickWebhook, kick_webhook
from web.push import EventBuffer, PushListener, PushStore

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CHAT = "chat.message.sent"
REDEEM = "channel.reward.redemption.updated"


def pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def signed(body: bytes, *, event_id: str = "01HEVENT0001", kind: str = CHAT, at: float | None = None,
           key: rsa.RSAPrivateKey = KEY, **headers: str) -> dict[str, str]:
    stamp = iso(time.time() if at is None else at)
    signature = key.sign(f"{event_id}.{stamp}.".encode() + body, padding.PKCS1v15(), hashes.SHA256())
    return {
        "Kick-Event-Message-Id": event_id, "Kick-Event-Subscription-Id": "01HSUB", "Kick-Event-Type": kind,
        "Kick-Event-Version": "1", "Kick-Event-Message-Timestamp": stamp,
        "Kick-Event-Signature": base64.b64encode(signature).decode(), **headers,
    }


class WebhookCase(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.events: list[dict] = []
        self.room = True
        self.keys = [pem(KEY)]
        self.fetches = 0
        self.now = 1000.0
        self.webhook = KickWebhook(self.deliver, fetch_key=self.fetch, clock=lambda: self.now)
        self.client = await self.serve(self.webhook)

    async def serve(self, webhook) -> TestClient:
        site = Site(SiteConfig(self.tmp.name, 30), PushStore(), limits=Limits(per_minute=3), kick=webhook)
        client = TestClient(TestServer(site.app()))
        await client.start_server()

        async def stop():
            await client.close()
            await asyncio.get_running_loop().shutdown_default_executor()

        self.addAsyncCleanup(stop)
        return client

    def deliver(self, event, *, expires_at, keep):
        if self.room:
            self.events.append({**event, "expires_at": expires_at, "keep": keep})
        return self.room

    async def fetch(self) -> bytes:
        self.fetches += 1
        key = self.keys[0] if len(self.keys) == 1 else self.keys.pop(0)
        if isinstance(key, Exception):
            raise key
        return key

    async def post(self, body: bytes = b'{"content":"hi"}', headers=None, client=None, **kwargs) -> int:
        headers = signed(body, **kwargs) if headers is None else headers
        async with (client or self.client).post("/kick/webhook", data=body, headers=headers) as r:
            return r.status


class Webhook(WebhookCase):
    async def test_accepted(self):
        body = '{"content": "h\u00e9 \U0001f600",  "created_at": "nonsense"}'.encode()
        self.assertEqual(await self.post(body), 200)
        event, = self.events
        self.assertEqual((event["source"], event["id"], event["kind"], event["version"]), ("kick", "01HEVENT0001", CHAT, "1"))
        self.assertEqual(event["payload"]["content"], "h\u00e9 \U0001f600")
        self.assertFalse(event["keep"])
        self.assertAlmostEqual(event["expires_at"], time.time() + 60, delta=5)

    async def test_off(self):
        client = await self.serve(None)
        self.assertEqual(await self.post(client=client), 404)
        self.assertIsNone(kick_webhook(Settings(), self.deliver))
        self.assertIsInstance(kick_webhook(Settings(kick_enabled=True, site_push_token="t"), self.deliver), KickWebhook)

    async def test_other_methods_and_paths(self):
        self.assertIn((await self.client.get("/kick/webhook")).status, (404, 405))
        self.assertEqual((await self.client.post("/", data=b"x")).status, 405)
        self.assertEqual((await self.client.post("/kick/webhook/", data=b"x")).status, 405)

    async def test_bad_signatures(self):
        body = b'{"a":1}'
        good = signed(body)
        self.assertEqual(await self.post(body, signed(body, key=OTHER_KEY)), 401)
        self.assertEqual(await self.post(b'{"a":2}', good), 401)
        self.assertEqual(await self.post(body, {**good, "Kick-Event-Message-Id": "01HEVENT0002"}), 401)
        self.assertEqual(await self.post(body, {**good, "Kick-Event-Message-Timestamp": iso(time.time() - 1)}), 401)
        self.assertEqual(self.events, [])
        self.assertEqual(await self.post(body, good), 200)

    async def test_nonsense_is_refused_without_looking_for_the_key(self):
        body = b"{}"
        good = signed(body)
        for headers in (
            {}, {**good, "Kick-Event-Signature": "!!"}, {**good, "Kick-Event-Signature": "YQ=="},
            {**good, "Kick-Event-Message-Id": "a b"}, {**good, "Kick-Event-Message-Id": "x" * 65},
            {**good, "Kick-Event-Message-Timestamp": "yesterday"}, {**good, "Kick-Event-Type": "<x>"},
            {**good, "Kick-Event-Version": "one"},
        ):
            self.assertEqual(await self.post(body, headers), 400, headers)
        big = b"x" * (MAX_BODY_BYTES + 1)
        self.assertEqual(await self.post(big, good), 413)

        async def chunks():
            for _ in range(5):
                yield b"x" * (MAX_BODY_BYTES // 4)

        async with self.client.post("/kick/webhook", data=chunks(), headers=good) as r:
            self.assertEqual(r.status, 413)
        self.assertEqual(self.fetches, 0)

    async def test_twice(self):
        body = b'{"a":1}'
        headers = signed(body)
        self.assertEqual({await self.post(body, headers) for _ in range(3)}, {200})
        both = await asyncio.gather(*(self.post(body, signed(body, event_id="01HEVENT0002")) for _ in range(5)))
        self.assertEqual(set(both), {200})
        self.assertEqual([e["id"] for e in self.events], ["01HEVENT0001", "01HEVENT0002"])

    async def test_old_chat_is_dropped_but_not_refused(self):
        now = time.time()
        with self.assertLogs("web.kick", "WARNING"):
            self.assertEqual(await self.post(at=now - 120), 200)
            # A retry with a new timestamp
            body = json.dumps({"created_at": iso(now - 120)}).encode()
            self.assertEqual(await self.post(body, event_id="01HEVENT0002"), 200)
        self.assertEqual(self.events, [])
        self.assertEqual(await self.post(at=now - 30, event_id="01HEVENT0003"), 200)
        self.assertEqual(len(self.events), 1)

    async def test_other_events_may_be_hours_late(self):
        self.assertEqual(await self.post(kind=REDEEM, at=time.time() - 6 * 3600), 200)
        event, = self.events
        self.assertTrue(event["keep"])
        with self.assertLogs("web.kick", "WARNING"):
            self.assertEqual(await self.post(kind=REDEEM, at=time.time() - 30 * 3600, event_id="01HEVENT0002"), 200)
        self.assertEqual(len(self.events), 1)

    async def test_a_clock_that_is_behind(self):
        with self.assertLogs("web.kick", "WARNING") as logs:
            self.assertEqual(await self.post(at=time.time() + 4000), 200)
        self.assertIn("clock", logs.output[0])
        self.assertAlmostEqual(self.events[0]["expires_at"], time.time() + 60, delta=5)

    async def test_no_room(self):
        self.room = False
        with self.assertLogs("web.kick", "WARNING"):
            self.assertEqual(await self.post(kind=REDEEM), 503)
        self.room = True
        self.assertEqual(await self.post(kind=REDEEM), 200)
        self.assertEqual(len(self.events), 1)

    async def test_signed_nonsense(self):
        with self.assertLogs("web.kick", "WARNING"):
            self.assertEqual(await self.post(b"[1]"), 200)
            self.assertEqual(await self.post(b"[" * 60000, event_id="01HEVENT0002"), 200)
        self.assertEqual(self.events, [])

    async def test_new_key(self):
        self.assertEqual(await self.post(), 200)
        self.keys = [pem(OTHER_KEY)]
        self.now += 61
        results = await asyncio.gather(*(
            self.post(key=OTHER_KEY, event_id=f"01HEVENT100{i}") for i in range(5)
        ))
        self.assertEqual(results, [200] * 5)
        self.assertEqual(self.fetches, 2)

    async def test_bad_requests_cannot_make_it_fetch_the_key_often(self):
        await self.post()
        for i in range(20):
            await self.post(key=OTHER_KEY)
        self.assertEqual(self.fetches, 1)
        self.now += 61
        for i in range(5):
            await self.post(key=OTHER_KEY)
        self.assertEqual(self.fetches, 2)

    async def test_no_key(self):
        self.keys = [KickUnavailable("down"), b"not a key", pem(KEY)]
        with self.assertLogs("web.kick", "WARNING"):
            self.assertEqual(await self.post(), 503)
            self.assertEqual(await self.post(), 503)
            self.assertEqual(self.fetches, 1)
            self.now += 11
            self.assertEqual(await self.post(), 503)
        self.now += 11
        self.assertEqual(await self.post(), 200)

    async def test_the_old_key_stays_when_a_fetch_fails(self):
        self.keys = [pem(KEY), KickUnavailable("down")]
        await self.post()
        self.now += 61
        with self.assertLogs("web.kick", "WARNING"):
            self.assertEqual(await self.post(key=OTHER_KEY), 401)
        self.assertEqual(await self.post(event_id="01HEVENT0002"), 200)

    async def test_limits(self):
        # Not the pages' limit (3 a minute here)
        for i in range(10):
            self.assertEqual(await self.post(event_id=f"01HEVENT200{i}"), 200)
        ip = {"CF-Connecting-IP": "1.2.3.4"}
        for _ in range(MAX_BAD_PER_MINUTE):
            self.assertEqual(await self.post(headers=ip), 400)
        self.assertEqual(await self.post(headers=ip), 429)
        self.assertEqual(await self.post(event_id="01HEVENT3000"), 200)
        self.now += 61
        self.assertEqual(await self.post(headers=ip), 400)


class Buffer(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.buffer = EventBuffer(lambda: self.now)

    def test_age_and_acknowledgements(self):
        self.buffer.add("a", b"a", 10, keep=False)
        self.buffer.add("b", b"b", 100, keep=True)
        self.buffer.add("c", b"c", 20, keep=False)
        self.assertEqual(self.buffer.lines(), [b"b", b"a", b"c"])
        self.now = 15
        self.assertEqual(self.buffer.lines(), [b"b", b"c"])
        self.buffer.acknowledged("b")
        self.buffer.acknowledged("unknown")
        self.assertEqual(self.buffer.lines(), [b"c"])

    def test_count(self):
        with mock.patch.multiple(push, MAX_BRIEF_EVENTS=3, MAX_KEPT_EVENTS=2):
            for i in range(5):
                self.assertTrue(self.buffer.add(f"c{i}", f"c{i}".encode(), 10, keep=False))
            self.assertEqual([self.buffer.add(f"k{i}", f"k{i}".encode(), 10, keep=True) for i in range(3)],
                             [True, True, False])
            self.assertEqual(self.buffer.lines(), [b"k0", b"k1", b"c2", b"c3", b"c4"])


def event(event_id: str, **payload) -> dict:
    return {"source": "kick", "id": event_id, "kind": CHAT, "version": "1", "at": time.time(), "payload": payload}


class ToTheBot(AsyncTestCase):
    """The site's listener and the bot's publisher, over a real connection."""

    async def asyncSetUp(self):
        self.listener = PushListener(PushStore(), "secret", 0)
        await self.listener.start()
        self.addAsyncCleanup(self.listener.stop)
        self.handled: list[str] = []
        self.answer = True

    async def handle(self, line: dict) -> bool:
        self.handled.append(line["id"])
        return self.answer

    def bot(self, handler=None) -> SitePublisher:
        pub = SitePublisher("127.0.0.1", self.listener.port, "secret", min_backoff=0.02, max_backoff=0.05)
        pub.event_handler = handler
        self.addAsyncCleanup(pub.stop)
        pub.start()
        return pub

    def deliver(self, event_id: str, *, age: float = 60, keep: bool = False, **payload) -> bool:
        return self.listener.deliver(event(event_id, **payload), expires_at=time.time() + age, keep=keep)

    def waiting(self) -> int:
        return len(self.listener.events.lines())

    async def test_delivered_and_acknowledged(self):
        self.bot(self.handle)
        await until(lambda: self.listener._wants_events)
        for i in range(20):
            self.deliver(f"e{i}", content="half \ud83d and \u00e9")
        await until(lambda: not self.waiting())
        self.assertEqual(self.handled, [f"e{i}" for i in range(20)])

    async def test_kept_while_the_bot_is_away(self):
        self.deliver("old", age=-1)
        self.deliver("a")
        self.deliver("b", keep=True)
        self.bot(self.handle)
        await until(lambda: not self.waiting())
        self.assertEqual(self.handled, ["b", "a"])

    async def test_sent_again_after_a_dropped_connection(self):
        self.answer = False  # as if the connection dropped before the acknowledgement
        pub = self.bot(self.handle)
        await until(lambda: self.listener._wants_events)
        self.deliver("a")
        await until(lambda: self.handled == ["a"])
        self.assertEqual(self.waiting(), 1)
        self.answer = True
        self.listener._current.close()
        await until(lambda: pub.connections == 2 and not self.waiting())
        self.assertEqual(self.handled, ["a", "a"])

    async def test_a_handler_that_fails_is_not_acknowledged(self):
        async def fail(_line):
            raise ValueError("no")

        self.bot(fail)
        await until(lambda: self.listener._wants_events)
        with self.assertLogs("bot.sitepush", "ERROR") as logs:
            self.deliver("a")
            await until(lambda: logs.output)
        await asyncio.sleep(0.05)
        self.assertEqual(self.waiting(), 1)

    async def test_waits_for_the_bot_to_be_ready(self):
        pub = self.bot()
        sitepush.set_publisher(pub)
        self.addCleanup(sitepush.set_publisher, None)
        self.addCleanup(sitepush.set_event_handler, None)
        await until(lambda: pub.connected)
        self.deliver("a")
        await asyncio.sleep(0.05)
        self.assertFalse(self.listener._wants_events)
        self.assertEqual(self.waiting(), 1)
        sitepush.set_event_handler(self.handle)
        await until(lambda: not self.waiting())
        sitepush.set_event_handler(None)
        await until(lambda: not self.listener._wants_events)
        self.deliver("b")
        await asyncio.sleep(0.05)
        self.assertEqual((self.handled, self.waiting()), (["a"], 1))

    async def test_an_older_bot_gets_none(self):
        with mock.patch.object(sitepush, "PROTOCOL_VERSION", 4):
            pub = self.bot(self.handle)
            await until(lambda: pub.connected and self.listener._current is not None)
            self.deliver("a")
            await asyncio.sleep(0.05)
        self.assertEqual((self.handled, self.waiting()), ([], 1))
        self.assertTrue(pub.connected)

    async def test_the_longest_event_fits_in_a_line(self):
        self.bot(self.handle)
        await until(lambda: self.listener._wants_events)
        self.deliver("a", content="\u00e9" * (MAX_BODY_BYTES // 2))
        await until(lambda: not self.waiting())
        self.assertEqual(self.listener.events.lines(), [])


if __name__ == "__main__":
    unittest.main()
