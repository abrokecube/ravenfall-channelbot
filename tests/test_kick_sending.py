"""Splitting and sending Kick chat (bot/kick/text.py, bot/kick/sending.py)."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from bot.kick import api as api_module
from bot.kick.api import KickError, KickForbidden, KickRateLimited, KickTokenRefused, KickUnavailable, _retry_after
from bot.kick.auth import KickLoginNeeded
from bot.kick.sending import INTERVAL_S, MAX_AGE_S, MAX_QUEUED, RATE_LIMITED_S, ChannelSender, SendStatus
from bot.kick.text import MAX_BYTES, MAX_CHARS, clean, graphemes, split_message
from tests.async_case import AsyncTestCase
from tests.fake_kick import KickCase, until

FAMILY = "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466"  # 25 bytes, one character
SCOTLAND = "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f"


class Splitting(unittest.TestCase):
    def test_graphemes(self):
        for text, expected in (
            ("abc", 3), ("e\u0301", 1), (FAMILY, 1), (FAMILY * 3, 3), ("\U0001f44d\U0001f3fd", 1),
            ("\U0001f1e9\U0001f1ea\U0001f1eb\U0001f1f7", 2), ("\U0001f1e9\U0001f1ea\U0001f1eb", 2),
            (SCOTLAND, 1), ("1\ufe0f\u20e3", 1), ("\u1112\u1161\u11ab", 1), ("\ud55c\uae00", 2), ("\r\n", 1),
            ("a\u200d\U0001f466", 2), ("\u0e01\u0e33", 1), ("\u2764\ufe0f\u200d\U0001f525", 1),
        ):
            with self.subTest(text):
                self.assertEqual(len(graphemes(text)), expected)
                self.assertEqual("".join(graphemes(text)), text)

    def test_short_and_empty(self):
        self.assertEqual(split_message(" hello  world "), ["hello  world"])
        self.assertEqual(split_message(" \n\t "), [])
        self.assertEqual(split_message("one\r\ntwo\x00"), ["one two"])
        self.assertEqual(split_message("x" * MAX_CHARS), ["x" * MAX_CHARS])

    def test_half_a_surrogate_pair(self):
        self.assertEqual(clean("\ud83d\ude00"), "\U0001f600")
        clean("a\ud83db").encode("utf-8")

    def test_cuts_between_words(self):
        text = " ".join(["word"] * 300)
        parts = split_message(text)
        self.assertEqual(" ".join(parts), text)
        self.assertEqual(len(parts[0]), 499)
        self.assertEqual(split_message("aaaa bbbb", max_chars=4), ["aaaa", "bbbb"])
        self.assertEqual(split_message("aaaa bbbb", max_chars=6), ["aaaa", "bbbb"])
        self.assertEqual(split_message("aaaaaaaaaa", max_chars=4), ["aaaa", "aaaa", "aa"])

    def test_no_later_part_is_a_command(self):
        for sign in "!?":
            parts = split_message("a" * 495 + f" {sign}join " + "b" * 600)
            self.assertEqual(parts[1], f"\u00b7 {sign}join")
            parts = split_message("a" * 499 + " " + sign * 1200)
            self.assertEqual("".join(p.removeprefix("\u00b7 ") for p in parts[1:]), sign * 1200)
            for part in parts:
                self.assertFalse(part.startswith(("!", "?")))
                self.assertLessEqual(len(part), MAX_CHARS)
        self.assertEqual(split_message("!join"), ["!join"])  # the sender's own choice

    def test_both_limits_without_cutting_a_character(self):
        for text in (FAMILY * 700, "\u00e9" * 1200, "\u4e2d" * 1500, SCOTLAND * 200, "e\u0301" * 900):
            parts = split_message(text)
            self.assertGreater(len(parts), 1)
            self.assertEqual("".join(parts), text)
            whole = set(graphemes(text))
            for part in parts:
                self.assertLessEqual(len(graphemes(part)), MAX_CHARS)
                self.assertLessEqual(len(part.encode()), MAX_BYTES)
                self.assertLessEqual(set(graphemes(part)), whole)

    def test_one_character_over_the_byte_limit(self):
        text = "a" + "\u0301" * 3000
        parts = split_message(text)
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(len(p.encode()) <= MAX_BYTES for p in parts))


class FakeLogin:
    town = "town"

    def __init__(self):
        self.answers: list = []
        self.rejected: list = []

    async def token(self, rejected=None):
        self.rejected.append(rejected)
        answer = self.answers.pop(0) if self.answers else "token"
        if isinstance(answer, Exception):
            raise answer
        return answer


class Sending(AsyncTestCase):
    async def asyncSetUp(self):
        self.now = 1000.0
        self.posts: list[tuple[float, str, str | None]] = []
        self.answers: list = []
        self.login = FakeLogin()
        self.sent_ids: list[str] = []

        async def sleep(seconds):
            self.now += seconds
            await asyncio.sleep(0)

        async def send_chat(_token, text, reply_to=None):
            self.posts.append((self.now, text, reply_to))
            answer = self.answers.pop(0) if self.answers else None
            if callable(answer):
                await answer()
            if isinstance(answer, Exception):
                raise answer
            return f"m{len(self.posts)}"

        self.sender = ChannelSender(
            mock.Mock(send_chat=send_chat), self.login, clock=lambda: self.now, sleep=sleep,
            on_sent=self.sent_ids.append,
        )
        self.start()

    def start(self):
        self.worker = asyncio.create_task(self.sender.run())
        self.addAsyncCleanup(self.stop, self.worker)

    @staticmethod
    async def stop(worker):
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_pace_order_and_ids(self):
        results = await asyncio.gather(*(self.sender.send(f"m{i}", f"r{i}") for i in range(4)))
        self.assertTrue(all(r.ok for r in results))
        self.assertEqual([x[1:] for x in self.posts], [(f"m{i}", f"r{i}") for i in range(4)])
        times = [x[0] for x in self.posts]
        for before, after in zip(times, times[1:]):
            self.assertAlmostEqual(after - before, INTERVAL_S)
        self.assertEqual([r.message_ids for r in results], [("m1",), ("m2",), ("m3",), ("m4",)])
        self.assertEqual(self.sent_ids, ["m1", "m2", "m3", "m4"])

    async def test_long_message_replies_once(self):
        result = await self.sender.send("x" * 1200, "parent")
        self.assertEqual([(len(t), r) for _, t, r in self.posts], [(500, "parent"), (500, None), (200, None)])
        self.assertEqual(len(result.message_ids), 3)

    async def test_nothing_to_send(self):
        self.assertIs((await self.sender.send("  ")).status, SendStatus.FAILED)
        self.assertEqual(self.posts, [])

    async def test_too_fast(self):
        self.answers = [KickRateLimited("slow", None), KickRateLimited("slow", 20), None]
        with self.assertLogs("bot.kick.sending", "WARNING"):
            self.assertTrue((await self.sender.send("hi")).ok)
        times = [x[0] for x in self.posts]
        self.assertEqual([round(b - a) for a, b in zip(times, times[1:])], [round(RATE_LIMITED_S), 20])

    async def test_a_wait_past_the_deadline_gives_up_at_once(self):
        self.answers = [KickRateLimited("slow", MAX_AGE_S * 10)]
        with self.assertLogs("bot.kick.sending", "WARNING"):
            result = await self.sender.send("hi")
            self.assertIs(result.status, SendStatus.DROPPED)
            self.assertIs((await self.sender.send("again")).status, SendStatus.DROPPED)
        self.assertEqual(self.now, 1000.0)
        self.now += MAX_AGE_S * 10
        self.assertTrue((await self.sender.send("later")).ok)

    async def test_never_twice_when_it_may_be_posted(self):
        self.answers = [None, KickUnavailable("timeout")]
        with self.assertLogs("bot.kick.sending", "WARNING"):
            result = await self.sender.send("x" * 1200)
        self.assertIs(result.status, SendStatus.UNKNOWN)
        self.assertEqual(result.message_ids, ("m1",))
        self.assertEqual(len(self.posts), 2)

    async def test_again_when_it_cannot_be_posted(self):
        self.answers = [KickUnavailable("no route", may_have_worked=False)] * 3
        self.assertTrue((await self.sender.send("hi")).ok)
        self.assertEqual(len(self.posts), 4)

    async def test_refused(self):
        self.answers = [KickError("banned")]
        with self.assertLogs("bot.kick.sending", "WARNING"):
            result = await self.sender.send("hi")
        self.assertEqual((result.status, result.error), (SendStatus.FAILED, "banned"))
        self.assertTrue((await self.sender.send("next")).ok)

    async def test_token_refused_once_and_twice(self):
        self.login.answers = ["old", "new"]
        self.answers = [KickTokenRefused("401")]
        self.assertTrue((await self.sender.send("hi")).ok)
        self.assertEqual(self.login.rejected, [None, "old"])
        self.answers = [KickTokenRefused("401"), KickTokenRefused("401")]
        with self.assertLogs("bot.kick.sending", "WARNING"):
            self.assertIs((await self.sender.send("hi")).status, SendStatus.FAILED)

    async def test_no_login(self):
        self.login.answers = [KickLoginNeeded("log in")]
        with self.assertNoLogs("bot.kick.sending", "WARNING"):
            self.assertIs((await self.sender.send("hi")).status, SendStatus.NO_LOGIN)
        self.assertEqual(self.posts, [])

    async def test_waits_for_a_token(self):
        self.login.answers = [KickUnavailable("down"), KickUnavailable("down")]
        self.assertTrue((await self.sender.send("hi")).ok)
        self.assertGreater(self.now, 1005)

    async def test_full_queue(self):
        gate = asyncio.Event()
        self.answers = [gate.wait]
        first = asyncio.create_task(self.sender.send("first"))
        await until(lambda: self.posts)
        waiting = [asyncio.create_task(self.sender.send(str(i))) for i in range(MAX_QUEUED - 1)]
        await asyncio.sleep(0)
        with self.assertLogs("bot.kick.sending", "WARNING"):
            self.assertIs((await self.sender.send("too many")).status, SendStatus.DROPPED)
        gate.set()
        self.assertTrue(all(r.ok for r in await asyncio.gather(first, *waiting)))
        self.assertTrue((await self.sender.send("room again")).ok)

    async def test_cancelled_while_waiting(self):
        gate = asyncio.Event()
        self.answers = [gate.wait]
        first = asyncio.create_task(self.sender.send("first"))
        await until(lambda: self.posts)
        second = asyncio.create_task(self.sender.send("second"))
        await asyncio.sleep(0)
        second.cancel()
        gate.set()
        await first
        await self.sender.send("third")
        self.assertEqual([x[1] for x in self.posts], ["first", "third"])

    async def test_stopping(self):
        self.answers = [asyncio.Event().wait]
        first = asyncio.create_task(self.sender.send("first"))
        await until(lambda: self.posts)
        second = asyncio.create_task(self.sender.send("second"))
        await asyncio.sleep(0)
        await self.stop(self.worker)
        self.sender.close()
        self.assertIs((await first).status, SendStatus.UNKNOWN)
        self.assertIs((await second).status, SendStatus.FAILED)
        self.assertIs((await self.sender.send("third")).status, SendStatus.FAILED)


class SendCalls(KickCase):
    async def test_errors(self):
        async def hang():
            await asyncio.sleep(1)

        for answer, error in (
            ((429, {}, {"Retry-After": "7"}), KickRateLimited),
            ((401, {}), KickTokenRefused),
            ((500, "oops"), KickUnavailable),
            ((200, "not json"), KickUnavailable),
            ((200, {"data": {"is_sent": False}}), KickError),
            ((403, {"message": "no access-0 client-secret"}), KickForbidden),
            (hang, KickUnavailable),
        ):
            with self.subTest(answer), mock.patch.object(api_module, "TIMEOUT", api_module.aiohttp.ClientTimeout(total=0.3)):
                self.kick.answers["chat"] = [answer]
                with self.assertRaises(error) as raised:
                    await self.api.send_chat("access-0", "hi")
                self.assertIs(type(raised.exception), error)
                self.assertNotIn("access-0", str(raised.exception))
                self.assertNotIn("client-secret", str(raised.exception))
                if error is KickRateLimited:
                    self.assertEqual(raised.exception.retry_after, 7)
                if error is KickUnavailable:
                    self.assertTrue(raised.exception.may_have_worked)

    async def test_request(self):
        self.assertEqual(await self.api.send_chat("access-0", "hi", "parent"), "m1")
        self.assertEqual(self.kick.called("chat"), [{"type": "bot", "content": "hi", "reply_to_message_id": "parent"}])

    async def test_nobody_there(self):
        api = api_module.KickApi(api_url="http://127.0.0.1:1")
        with self.assertRaises(KickUnavailable) as raised:
            await api.send_chat("access-0", "hi")
        self.assertFalse(raised.exception.may_have_worked)

    def test_retry_after(self):
        self.assertIsNone(_retry_after(None))
        self.assertIsNone(_retry_after("soon"))
        self.assertEqual(_retry_after("3"), 3)
        self.assertEqual(_retry_after("Wed, 21 Oct 2015 07:28:00 GMT"), 0)


if __name__ == "__main__":
    unittest.main()
