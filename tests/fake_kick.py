"""A Kick of our own on this machine, for tests of `bot/kick/`."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import socket
import time
from contextlib import asynccontextmanager
from typing import Any
from unittest import mock

from aiohttp import web
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot.clients.session import close_session
from bot.config import ChannelConfig, Settings
from bot.kick import store
from bot.kick.api import KickApi
from bot.kick.auth import SCOPES
from bot.kick.store import SavedLogin
from database import models
from tests.async_case import AsyncTestCase

CLIENT_SECRET = "client-secret"
APP_TOKEN = "app-token"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def kick_channel(name: str = "town", channel_id: str = "1", kick_user_id: str = "100", **kwargs) -> ChannelConfig:
    return ChannelConfig.from_dict({
        "channel_id": channel_id, "channel_name": name, "rf_query_url": "http://localhost:1",
        "sandboxie_box": name, "ravenfall_start_script": "", "middleman_connection_id": name,
        "platforms": ["kick"], "kick_user_id": kick_user_id, **kwargs,
    })


def kick_settings(**values) -> Settings:
    return Settings(**{
        "kick_enabled": True, "kick_client_id": "client-id", "kick_client_secret": CLIENT_SECRET,
        "kick_bot_user_id": "900", "kick_redirect_uri": f"http://127.0.0.1:{free_port()}/kick/callback", **values,
    })


async def until(check, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("it never happened")
        await asyncio.sleep(0.005)


class FakeKick:
    """Kick's login server and API. `answers` replaces an endpoint's next answers, in order."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.answers: dict[str, list[Any]] = {}
        self.refresh_tokens = {"refresh-0"}
        self.access_tokens: dict[str, str] = {"access-0": "100"}  # token -> user id
        self.codes: dict[str, tuple[str, str]] = {}  # code -> (user id, PKCE challenge)
        self.scope: str | None = " ".join(SCOPES)
        self.expires_in: Any = 7200
        self.posted: list[tuple[str, str]] = []  # (channel, text)
        self.subscribed: list[dict[str, Any]] = []
        self.counter = 0
        self.url = ""

    def called(self, name: str) -> list[dict[str, Any]]:
        return [data for n, data in self.requests if n == name]

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/oauth/token", self._token)
        app.router.add_get("/public/v1/users", self._users)
        app.router.add_post("/public/v1/chat", self._chat)
        app.router.add_get("/public/v1/events/subscriptions", self._list)
        app.router.add_post("/public/v1/events/subscriptions", self._subscribe)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        await self._runner.cleanup()

    def api(self) -> KickApi:
        return KickApi("client-id", CLIENT_SECRET, api_url=self.url, login_url=self.url)

    async def _planned(self, name: str, data: dict[str, Any]) -> web.StreamResponse | None:
        self.requests.append((name, data))
        planned = self.answers.get(name)
        if not planned:
            return None
        answer = planned.pop(0)
        if callable(answer):
            answer = await answer()
        if answer is None:
            return None
        status, body, *headers = answer
        if isinstance(body, str):
            return web.Response(status=status, text=body, headers=headers[0] if headers else None)
        return web.json_response(body, status=status, headers=headers[0] if headers else None)

    def issue(self, user_id: str) -> dict[str, Any]:
        self.counter += 1
        access, refresh = f"access-{self.counter}", f"refresh-{self.counter}"
        self.access_tokens[access] = user_id
        self.refresh_tokens.add(refresh)
        body = {"access_token": access, "refresh_token": refresh, "expires_in": self.expires_in, "token_type": "Bearer"}
        return body if self.scope is None else {**body, "scope": self.scope}

    async def _token(self, request: web.Request) -> web.StreamResponse:
        form = dict(await request.post())
        grant = form["grant_type"]
        if (planned := await self._planned(grant, form)) is not None:
            return planned
        if form.get("client_secret") != CLIENT_SECRET:
            return web.json_response({"error": "invalid_client"}, status=401)
        if grant == "client_credentials":
            return web.json_response({"access_token": APP_TOKEN, "expires_in": 7200})
        if grant == "refresh_token":
            if form["refresh_token"] not in self.refresh_tokens:
                return web.json_response({"error": f"Invalid request {form['refresh_token']}"}, status=400)
            self.refresh_tokens.discard(form["refresh_token"])
            return web.json_response(self.issue("100"))
        user_id, challenge = self.codes.pop(form["code"], ("", ""))
        given = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).decode().rstrip("=")
        if not user_id or given != challenge:
            return web.json_response({"error": "Invalid request"}, status=400)
        return web.json_response(self.issue(user_id))

    def _user(self, request: web.Request) -> str:
        return self.access_tokens.get(request.headers.get("Authorization", "").removeprefix("Bearer "), "")

    async def _users(self, request: web.Request) -> web.StreamResponse:
        if (planned := await self._planned("users", {})) is not None:
            return planned
        user_id = self._user(request)
        if not user_id:
            return web.json_response({"message": "Unauthorized"}, status=401)
        return web.json_response({"data": [{"user_id": int(user_id), "name": f"User{user_id}"}]})

    async def _chat(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        if (planned := await self._planned("chat", body)) is not None:
            return planned
        user_id = self._user(request)
        if not user_id:
            return web.json_response({"message": "Unauthorized"}, status=401)
        self.posted.append((user_id, body["content"]))
        return web.json_response({"data": {"is_sent": True, "message_id": f"m{len(self.posted)}"}, "message": "OK"})

    async def _list(self, request: web.Request) -> web.StreamResponse:
        if (planned := await self._planned("list", dict(request.query))) is not None:
            return planned
        wanted = request.query["broadcaster_user_id"]
        return web.json_response({"data": [x for x in self.subscribed if str(x["broadcaster_user_id"]) == wanted]})

    async def _subscribe(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        if (planned := await self._planned("subscribe", body)) is not None:
            return planned
        for event in body["events"]:
            self.subscribed.append({
                "id": f"s{len(self.subscribed)}", "event": event["name"], "version": event["version"],
                "broadcaster_user_id": body["broadcaster_user_id"], "method": body["method"],
            })
        return web.json_response({"data": [{**x, "subscription_id": "s"} for x in body["events"]]})


class KickCase(AsyncTestCase):
    """A fake Kick and an empty database."""

    async def asyncSetUp(self) -> None:
        self.kick = FakeKick()
        await self.kick.start()
        self.addAsyncCleanup(self.kick.stop)
        self.addAsyncCleanup(close_session)
        self.api = self.kick.api()

        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(models.KickAuth.__table__.create)

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(engine) as session:
                yield session
                await session.commit()

        self.enterContext(mock.patch.object(store, "get_async_session", session_factory))

    async def save(self, kick_user_id: str = "100", *, number: int = 0, expires_in: float = 7200,
                   scopes: tuple[str, ...] = SCOPES) -> None:
        self.kick.access_tokens[f"access-{number}"] = kick_user_id
        self.kick.refresh_tokens.add(f"refresh-{number}")
        await store.save_login(SavedLogin(
            kick_user_id, f"User{kick_user_id}", f"access-{number}", f"refresh-{number}", scopes,
            time.time() + expires_in,
        ))
