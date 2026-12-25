"""Kick logins: tokens, refreshing them, and the login page (bot/kick/auth.py, login.py, store.py)."""

from __future__ import annotations

import asyncio
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import aiohttp

from bot.kick import auth, login as login_module, store
from bot.kick.api import KickAppRefused, KickError, KickTokenRefused, KickUnavailable
from bot.kick.auth import SCOPES, AppToken, ChannelLogin, KickLoginNeeded
from bot.kick.login import LoginPages, parse_redirect_uri
from tests.fake_kick import CLIENT_SECRET, KickCase, free_port, until

INVALID = (400, {"error": "Invalid request"})


class RedirectUri(unittest.TestCase):
    def test_only_this_machine(self):
        address = parse_redirect_uri("http://localhost:17564/kick/callback")
        self.assertEqual((address.host, address.port, address.path), ("localhost", 17564, "/kick/callback"))
        self.assertEqual(address.start_url, "http://localhost:17564/")
        self.assertEqual(parse_redirect_uri("http://[::1]:80/x").start_url, "http://[::1]:80/")
        for uri in (
            "https://localhost:1/x", "http://example.com:1/x", "http://0.0.0.0:1/x", "http://localhost/x",
            "http://localhost.example.com:1/x", "http://localhost@example.com:1/x", "http://localhost:1",
            "http://localhost:1/x?a=b", "http://localhost:1/x#a", "http://192.168.1.2:1/x", "http://localhost:99999/x",
            "", "nonsense", "http://[::1/x",
        ):
            with self.subTest(uri), self.assertRaises(ValueError):
                parse_redirect_uri(uri)


class Tokens(KickCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.login = ChannelLogin(self.api, "100", "town")

    async def test_saved_login(self):
        with self.assertRaises(KickLoginNeeded):
            await self.login.token()
        await self.save()
        self.assertEqual(await self.login.token(), "access-0")
        self.assertEqual(self.kick.requests, [])

    async def test_refreshed_before_it_expires_and_both_saved(self):
        await self.save(expires_in=60)
        self.assertEqual(await self.login.token(), "access-1")
        saved = await store.load_login("100")
        self.assertEqual((saved.access_token, saved.refresh_token), ("access-1", "refresh-1"))
        self.assertAlmostEqual(saved.expires_at, time.time() + 7200, delta=5)

    async def test_one_refresh_at_a_time(self):
        await self.save()
        await self.login.token()
        tokens = await asyncio.gather(*(self.login.token(rejected="access-0") for _ in range(10)))
        self.assertEqual(set(tokens), {"access-1"})
        self.assertEqual(len(self.kick.called("refresh_token")), 1)
        # Someone late with the old token gets the new one
        self.assertEqual(await self.login.token(rejected="access-0"), "access-1")
        self.assertEqual(len(self.kick.called("refresh_token")), 1)

    async def test_a_new_token_that_is_refused_too(self):
        await self.save()
        token = await self.login.token(rejected="access-0")
        with self.assertRaises(KickTokenRefused):
            await self.login.token(rejected=token)
        self.assertEqual(len(self.kick.called("refresh_token")), 1)

    async def test_a_slow_read_does_not_bring_back_the_old_tokens(self):
        await self.save()
        gate, real, reads = asyncio.Event(), auth.load_login, []

        async def load(kick_user_id):
            found = await real(kick_user_id)
            reads.append(found)
            if len(reads) == 1:
                await gate.wait()
            return found

        with mock.patch.object(auth, "load_login", load):
            slow = asyncio.create_task(self.login.token())
            await until(lambda: reads)
            self.assertEqual(await self.login.token(rejected=await self.login.token()), "access-1")
            gate.set()
            self.assertEqual(await slow, "access-1")
            self.assertEqual(await self.login.token(), "access-1")

    async def test_a_cancelled_caller_does_not_lose_the_new_token(self):
        gate = asyncio.Event()
        await self.save(expires_in=60)
        self.kick.answers["refresh_token"] = [lambda: self.wait_for(gate)]
        caller = asyncio.create_task(self.login.token())
        await until(lambda: self.kick.called("refresh_token"))
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        gate.set()
        await self.login.settle()
        self.assertEqual((await store.load_login("100")).refresh_token, "refresh-1")

    @staticmethod
    async def wait_for(event):
        await event.wait()

    async def test_trouble_at_kick_keeps_the_login(self):
        await self.save(expires_in=-10)
        for answer in ((500, "oops"), (503, {"error": "x"}), (403, "<html>blocked"), (429, {}), (200, "?"), (400, "<html>")):
            with self.subTest(answer):
                self.kick.answers["refresh_token"] = [answer]
                with self.assertRaises(KickError) as raised:
                    await self.login.token()
                self.assertNotIsInstance(raised.exception, KickLoginNeeded)
        self.assertFalse(self.login.refused)
        self.assertEqual(await self.login.token(), "access-1")

    async def test_a_token_still_good_is_used_while_kick_is_down(self):
        await self.save(expires_in=60)
        self.kick.answers["refresh_token"] = [(500, "oops")]
        self.assertEqual(await self.login.token(), "access-0")

    async def test_refused(self):
        await self.save(expires_in=-10)
        self.kick.refresh_tokens.clear()
        for _ in range(3):
            with self.assertRaises(KickLoginNeeded) as raised:
                await self.login.token()
            self.assertNotIn("refresh-0", str(raised.exception))
        self.assertEqual(len(self.kick.called("refresh_token")), 1)
        self.assertEqual((await store.load_login("100")).refresh_token, "refresh-0")
        # Kick changes its mind
        with self.assertRaises(KickLoginNeeded):
            await self.login.retry()
        self.assertTrue(self.login.refused)
        self.kick.refresh_tokens.add("refresh-0")
        await self.login.retry()
        self.assertEqual(await self.login.token(), "access-1")

    async def test_a_wrong_app_is_not_a_refused_login(self):
        await self.save(expires_in=-10)
        self.kick.answers["refresh_token"] = [(401, {"error": "invalid_client"})]
        with self.assertRaises(KickAppRefused):
            await self.login.token()
        self.assertFalse(self.login.refused)

    async def test_refreshed_by_another_process(self):
        await self.save(expires_in=60)
        self.kick.answers["refresh_token"] = [(500, "oops")]
        await self.login.token()  # has it in memory now
        self.kick.refresh_tokens.clear()
        await self.save(number=50)
        self.assertEqual(await self.login.token(), "access-50")
        self.assertFalse(self.login.refused)

    async def test_missing_permission(self):
        await self.save(scopes=("user:read",))
        with self.assertRaisesRegex(KickLoginNeeded, "chat:write"):
            await self.login.token()

    async def test_a_database_that_fails(self):
        await self.save(expires_in=60)
        with mock.patch.object(auth, "save_login", side_effect=store.StoreError("couldn't save")):
            with self.assertLogs("bot.kick.auth", "ERROR"):
                self.assertEqual(await self.login.token(), "access-1")
        await self.login.save()
        self.assertEqual((await store.load_login("100")).refresh_token, "refresh-1")

    async def test_tokens_stay_out_of_logs_and_errors(self):
        with self.assertLogs(level="DEBUG") as logs:
            await self.save()
            saved = await store.load_login("100")
        text = "".join(logs.output)
        self.assertIn("kick_auth", text)  # the statements are there
        self.assertNotIn("access-0", text + repr(saved))
        self.assertNotIn("refresh-0", text + repr(saved))
        with mock.patch.object(store, "get_async_session", side_effect=RuntimeError("access-0")):
            with self.assertRaises(store.StoreError) as raised:
                await store.save_login(saved)
        self.assertNotIn("access-0", str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)

    async def test_app_token(self):
        app = AppToken(self.api)
        self.assertEqual(await asyncio.gather(app.token(), app.token()), ["app-token", "app-token"])
        self.assertEqual(len(self.kick.called("client_credentials")), 1)
        await app.token(rejected="app-token")
        self.assertEqual(len(self.kick.called("client_credentials")), 2)
        self.kick.answers["client_credentials"] = [INVALID]
        with self.assertRaises(KickAppRefused):
            await app.token(rejected="app-token")


class LoginPage(KickCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.port = free_port()
        self.redirect = f"http://127.0.0.1:{self.port}/kick/callback"
        self.base = f"http://127.0.0.1:{self.port}"
        self.pages = LoginPages(self.api, self.redirect)
        self.browser = aiohttp.ClientSession()
        self.addAsyncCleanup(self.browser.close)
        self.login = ChannelLogin(self.api, "100", "town<1>")
        self.waiting = await self.wait(self.login)

    async def wait(self, login) -> asyncio.Task:
        task = asyncio.create_task(self.pages.wait_for(login))
        self.addAsyncCleanup(self.stop, task)
        await until(lambda: self.pages._runner is not None or task.done())
        return task

    @staticmethod
    async def stop(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def get(self, path: str, **kwargs) -> tuple[int, str]:
        async with self.browser.get(self.base + path, allow_redirects=False, **kwargs) as r:
            return r.status, await r.text()

    async def begin(self, user_id: str = "100") -> dict[str, str]:
        async with self.browser.get(f"{self.base}/login/{user_id}", allow_redirects=False) as r:
            self.assertEqual(r.status, 302)
            location = r.headers["Location"]
        self.assertTrue(location.startswith(self.kick.url + "/oauth/authorize?"))
        # Kick's page spoils the first 127.0.0.1 it sees
        self.assertLess(location.index("redirect=127.0.0.1"), location.index("redirect_uri="))
        return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}

    async def finish(self, query: dict[str, str], user_id: str) -> tuple[int, str]:
        self.kick.codes["the-code"] = (user_id, query["code_challenge"])
        return await self.get("/kick/callback", params={"code": "the-code", "state": query["state"]})

    async def test_log_in(self):
        status, page = await self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("town&lt;1&gt;", page)
        query = await self.begin()
        self.assertEqual(query["redirect_uri"], self.redirect)
        self.assertEqual(query["scope"].split(), list(SCOPES))
        self.assertEqual((query["code_challenge_method"], query["response_type"]), ("S256", "code"))
        with self.assertLogs(level="DEBUG") as logs:
            status, page = await self.finish(query, "100")
            self.assertEqual(status, 200, page)
            await asyncio.wait_for(self.waiting, 5)
        text = "".join(logs.output)
        for secret in ("the-code", "access-1", "refresh-1", CLIENT_SECRET, query["state"]):
            self.assertNotIn(secret, text)
        self.assertEqual(await self.login.token(), "access-1")
        saved = await store.load_login("100")
        self.assertEqual((saved.name, saved.refresh_token, saved.scopes), ("User100", "refresh-1", SCOPES))
        # The page is gone
        with self.assertRaises(aiohttp.ClientConnectionError):
            await self.get("/")

    async def test_wrong_account(self):
        with self.assertLogs("bot.kick.login", "WARNING"):
            status, page = await self.finish(await self.begin(), "555")
        self.assertEqual(status, 400)
        self.assertIn("User555", page)
        self.assertIsNone(await store.load_login("100"))
        self.assertIsNone(await store.load_login("555"))
        self.assertFalse(self.waiting.done())
        self.assertEqual((await self.finish(await self.begin(), "100"))[0], 200)

    async def test_state_is_checked_and_used_once(self):
        query = await self.begin()
        for state in ("", "wrong", query["state"] + "x"):
            self.assertEqual((await self.get("/kick/callback", params={"code": "c", "state": state}))[0], 400)
        self.assertEqual((await self.get("/kick/callback", params={"error": "<b>", "state": query["state"]}))[0], 400)
        self.assertEqual((await self.finish(query, "100"))[0], 400)
        self.assertEqual(self.kick.requests, [])
        with mock.patch.object(login_module, "ATTEMPT_LIFE_S", 0):
            self.assertEqual((await self.finish(await self.begin(), "100"))[0], 400)

    async def test_missing_permission(self):
        self.kick.scope = "user:read"
        status, page = await self.finish(await self.begin(), "100")
        self.assertEqual(status, 400)
        self.assertIn("chat:write", page)
        self.assertFalse(self.waiting.done())

    async def test_permissions_kick_does_not_mention(self):
        self.kick.scope = None
        self.assertEqual((await self.finish(await self.begin(), "100"))[0], 200)
        self.assertEqual((await store.load_login("100")).scopes, SCOPES)

    async def test_kick_down_during_the_login(self):
        self.kick.answers["authorization_code"] = [(500, "oops")]
        with self.assertLogs("bot.kick.login", "WARNING"):
            self.assertEqual((await self.finish(await self.begin(), "100"))[0], 502)
        self.assertFalse(self.waiting.done())

    async def test_other_names_for_this_machine(self):
        for path in ("/", "/login/100", "/kick/callback"):
            self.assertEqual((await self.get(path, headers={"Host": f"evil.example:{self.port}"}))[0], 403)

    async def test_two_towns(self):
        other = await self.wait(ChannelLogin(self.api, "200", "second"))
        await until(lambda: len(self.pages._waiting) == 2)
        self.assertEqual((await self.get("/login/300"))[0], 404)
        self.assertEqual((await self.finish(await self.begin("200"), "200"))[0], 200)
        await asyncio.wait_for(other, 5)
        _, page = await self.get("/")
        self.assertIn("town", page)
        self.assertNotIn("second", page)

    async def test_port_in_use(self):
        with self.assertRaisesRegex(KickError, str(self.port)):
            await LoginPages(self.api, self.redirect).wait_for(ChannelLogin(self.api, "200", "second"))

    async def test_a_refused_login_that_works_again(self):
        await self.save(expires_in=-10)
        self.kick.refresh_tokens.clear()
        login = ChannelLogin(self.api, "100", "town")
        with self.assertRaises(KickLoginNeeded):
            await login.token()
        with mock.patch.object(login_module, "RETRY_REFUSED_S", 0.02):
            task = await self.wait(login)
            await until(lambda: len(self.kick.called("refresh_token")) >= 3)
            self.kick.refresh_tokens.add("refresh-0")
            await asyncio.wait_for(task, 5)
        self.assertEqual(await login.token(), "access-1")


class Unavailable(KickCase):
    async def test_type(self):
        self.kick.answers["refresh_token"] = [(500, "oops")]
        with self.assertRaises(KickUnavailable):
            await self.api.refresh("refresh-0")


if __name__ == "__main__":
    unittest.main()
