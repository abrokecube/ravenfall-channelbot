"""RavenNest logins that fail, are cancelled or overlap. No network: `ClientSession` is faked."""

import asyncio
import unittest
from unittest import mock

import aiohttp

from async_case import AsyncTestCase
from ravenpy import ravenpy

TOKEN = '{"token": "abc"}'
REJECTED = '{"error": "no"}'


class FakeRavenNest:
    """Answers each login with the next of `answers`: a text, or an exception to raise."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.logins = 0
        self.gate = asyncio.Event()  # logins wait for it

    def __call__(self):  # aiohttp.ClientSession()
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None

    async def post(self, url, **kwargs):
        self.logins += 1
        answer = self.answers.pop(0)
        await self.gate.wait()
        await asyncio.sleep(0)  # a request never answers at once
        if isinstance(answer, BaseException):
            raise answer
        return mock.Mock(text=mock.AsyncMock(return_value=answer))


class LoginTest(AsyncTestCase):
    def fake(self, *answers) -> FakeRavenNest:
        server = FakeRavenNest(*answers)
        patcher = mock.patch.object(ravenpy.aiohttp, "ClientSession", server)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = ravenpy.RavenNest("user", "pass")
        self.api.refresh_items = mock.AsyncMock()
        return server

    async def start(self, count: int) -> list[asyncio.Task]:
        tasks = [asyncio.create_task(self.api._authenticate()) for _ in range(count)]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return tasks

    async def results(self, tasks):
        return await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)

    async def test_network_error_does_not_block_later_logins(self):
        server = self.fake(aiohttp.ClientConnectionError("down"), TOKEN)
        server.gate.set()
        with self.assertRaises(aiohttp.ClientConnectionError):
            await self.api.login()
        await asyncio.wait_for(self.api.login(), 5)
        self.assertTrue(self.api._auth)
        self.assertEqual(server.logins, 2)

    async def test_waiters_share_a_successful_login(self):
        server = self.fake(TOKEN)
        tasks = await self.start(3)
        server.gate.set()
        self.assertEqual(await self.results(tasks), [True, True, True])
        self.assertEqual(server.logins, 1)

    async def test_waiters_get_a_network_failure(self):
        error = aiohttp.ClientConnectionError("down")
        server = self.fake(error, TOKEN)
        tasks = await self.start(3)
        server.gate.set()
        self.assertEqual(await self.results(tasks), [error, False, False])
        self.assertEqual(server.logins, 1)
        self.assertTrue(await asyncio.wait_for(self.api._authenticate(), 5))

    async def test_waiters_get_a_rejection(self):
        server = self.fake(REJECTED, TOKEN)
        tasks = await self.start(3)
        with self.assertLogs(ravenpy.LOGGER, "ERROR"):
            server.gate.set()
            self.assertEqual(await self.results(tasks), [False, False, False])
        self.assertTrue(await asyncio.wait_for(self.api._authenticate(), 5))

    async def test_a_waiter_logs_in_when_the_login_is_cancelled(self):
        server = self.fake(TOKEN, TOKEN)
        first, *waiters = await self.start(3)
        first.cancel()
        server.gate.set()
        self.assertEqual(await self.results(waiters), [True, True])
        self.assertTrue(first.cancelled())
        self.assertEqual(server.logins, 2)

    async def test_a_later_login_works_after_a_cancelled_one(self):
        server = self.fake(TOKEN, TOKEN)
        (task,) = await self.start(1)
        task.cancel()
        await asyncio.wait([task])
        server.gate.set()
        self.assertTrue(await asyncio.wait_for(self.api._authenticate(), 5))

    async def test_a_cancelled_waiter_leaves_the_login_alone(self):
        server = self.fake(TOKEN)
        first, cancelled, other = await self.start(3)
        cancelled.cancel()
        await asyncio.wait([cancelled])
        server.gate.set()
        self.assertEqual(await self.results([first, other]), [True, True])
        self.assertEqual(server.logins, 1)

    async def get_through(self, *replies):
        """`_get` with these (status, body) replies, one after the other."""
        server = self.fake(TOKEN)
        server.gate.set()
        replies = list(replies)

        async def get(url, **kwargs):
            status, body = replies.pop(0)
            return mock.Mock(status=status, json=mock.AsyncMock(return_value=body))

        server.get = get
        self.api._auth = "expired"
        return await self.api._get("/x")

    async def test_a_get_after_a_new_login_returns_its_own_answer(self):
        self.assertEqual(await self.get_through((401, {"error": "expired"}), (200, {"data": 1})), {"data": 1})

    async def test_a_get_that_fails_again_raises(self):
        with self.assertLogs(ravenpy.LOGGER, "ERROR"), self.assertRaises(ravenpy.FetchError):
            await self.get_through((401, {}), (500, {}))


if __name__ == "__main__":
    unittest.main()
