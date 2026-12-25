"""The page where a person logs in to the towns' Kick channels.

It's served by the bot itself on the redirect URI's port, to this machine only, and only while a
town needs a login. Each login has its own one-use `state` and PKCE verifier, and must be for the
account of the town it was started for.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import logging
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from aiohttp import web

from bot.kick.api import KickApi, KickError
from bot.kick.auth import REQUIRED_SCOPES, SCOPES, ChannelLogin

logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = {"localhost": ("127.0.0.1", "::1"), "127.0.0.1": ("127.0.0.1",), "::1": ("::1",)}
ATTEMPT_LIFE_S = 900
MAX_ATTEMPTS = 50
RETRY_REFUSED_S = 3600


@dataclass(frozen=True)
class RedirectAddress:
    """Where Kick sends the browser back to, which is where the login page listens."""

    host: str
    port: int
    path: str

    @property
    def start_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}/"


def parse_redirect_uri(uri: str) -> RedirectAddress:
    """The redirect URI's parts. Raises ValueError if it isn't plain http on this machine."""
    try:
        parts = urlsplit(uri)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        raise ValueError("it isn't a URL") from None
    if parts.scheme != "http" or host not in LOOPBACK_HOSTS:
        raise ValueError("it must start with http://localhost, so only this machine can open the login page")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("it can't have a user name, ? or #")
    if not port:
        raise ValueError("it needs a port, like http://localhost:17564/kick/callback")
    if parts.path in ("", "/"):
        raise ValueError("it needs a path, like http://localhost:17564/kick/callback")
    return RedirectAddress(host, port, parts.path)


@dataclass(frozen=True)
class _Attempt:
    kick_user_id: str
    verifier: str
    started: float


@dataclass
class _Waiting:
    login: ChannelLogin
    done: asyncio.Event


class LoginPages:
    """Serves the login page while `wait_for` is waiting for a town."""

    def __init__(self, api: KickApi, redirect_uri: str):
        self.api = api
        self.redirect_uri = redirect_uri
        self.address = parse_redirect_uri(redirect_uri)
        self._waiting: dict[str, _Waiting] = {}  # by Kick user id
        self._attempts: dict[str, _Attempt] = {}  # by state
        self._runner: web.AppRunner | None = None
        self._lock = asyncio.Lock()

    async def wait_for(self, login: ChannelLogin) -> None:
        """Returns once the town has a working login. Raises KickError if the page can't be served."""
        waiting = _Waiting(login, asyncio.Event())
        self._waiting[login.kick_user_id] = waiting
        try:
            await self._serve()
            while True:
                try:
                    await asyncio.wait_for(waiting.done.wait(), RETRY_REFUSED_S)
                    return
                except asyncio.TimeoutError:
                    pass
                if login.refused:
                    try:
                        await login.retry()
                    except KickError:
                        continue
                    logger.info(f"Kick accepts the saved login of {login.town} again")
                    return
        finally:
            self._waiting.pop(login.kick_user_id, None)
            await asyncio.shield(self._stop_if_idle())

    async def _serve(self) -> None:
        async with self._lock:
            if self._runner is not None:
                return
            app = web.Application(client_max_size=1024)
            app.router.add_get("/", self._start_page)
            app.router.add_get("/login/{kick_user_id}", self._start_login)
            app.router.add_get(self.address.path, self._callback)
            # No access log: the address Kick sends the browser back to has the login's code in it
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
            await runner.setup()
            try:
                bound = False
                for host in LOOPBACK_HOSTS[self.address.host]:
                    try:
                        await web.TCPSite(runner, host, self.address.port).start()
                        bound = True
                    except OSError as e:
                        # A machine without IPv6 only has the first
                        if not bound:
                            raise KickError(
                                f"the login page can't use port {self.address.port} ({e.strerror or type(e).__name__})"
                            ) from None
            except BaseException:
                await runner.cleanup()
                raise
            self._runner = runner

    async def _stop_if_idle(self) -> None:
        async with self._lock:
            if not self._waiting and self._runner is not None:
                runner, self._runner = self._runner, None
                self._attempts.clear()
                await runner.cleanup()

    # Pages

    def _page(self, title: str, body: str, status: int = 200) -> web.Response:
        text = (
            f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f"<h1>{html.escape(title)}</h1>{body}</html>"
        )
        return web.Response(text=text, content_type="text/html", status=status, headers={
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
        })

    def _problem(self, text: str, status: int = 400) -> web.Response:
        return self._page("That didn't work", f'<p>{html.escape(text)}</p><p><a href="/">Back to the towns</a></p>', status)

    def _check_host(self, request: web.Request) -> None:
        """Another site can point its own name at 127.0.0.1; the browser still says that name."""
        try:
            host = urlsplit(f"//{request.host}").hostname
        except ValueError:
            host = None
        if host not in LOOPBACK_HOSTS:
            raise web.HTTPForbidden(text="Open this page as localhost")

    async def _start_page(self, request: web.Request) -> web.Response:
        self._check_host(request)
        rows = "".join(
            f'<li><a href="/login/{html.escape(user_id)}">{html.escape(waiting.login.town)}</a>'
            f" (Kick user id {html.escape(user_id)})</li>"
            for user_id, waiting in self._waiting.items()
        )
        return self._page("Kick logins", (
            "<p>These towns need a login. Kick uses the account your browser is logged in to, so log in "
            f"there as the town's own channel first (a private window helps).</p><ul>{rows}</ul>"
        ))

    async def _start_login(self, request: web.Request) -> web.Response:
        self._check_host(request)
        user_id = request.match_info["kick_user_id"]
        if user_id not in self._waiting:
            return self._problem("That town doesn't need a login.", 404)
        now = time.monotonic()
        self._attempts = {k: v for k, v in self._attempts.items() if now - v.started < ATTEMPT_LIFE_S}
        while len(self._attempts) >= MAX_ATTEMPTS:
            del self._attempts[next(iter(self._attempts))]
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        self._attempts[state] = _Attempt(user_id, verifier, now)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        url = self.api.authorize_url(self.redirect_uri, SCOPES, state, challenge)
        return web.Response(status=302, headers={
            "Location": url, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
        })

    async def _callback(self, request: web.Request) -> web.Response:
        self._check_host(request)
        attempt = self._attempts.pop(request.query.get("state", ""), None)
        waiting = self._waiting.get(attempt.kick_user_id) if attempt is not None else None
        if attempt is None or waiting is None or time.monotonic() - attempt.started > ATTEMPT_LIFE_S:
            return self._problem("This login is too old, or didn't start here. Start it again.")
        if request.query.get("error"):
            return self._problem(f"Kick said no: {request.query['error'][:200]}")
        code = request.query.get("code")
        if not code:
            return self._problem("Kick didn't send a login code. Try again.")
        login = waiting.login
        try:
            tokens = await self.api.exchange_code(code, attempt.verifier, self.redirect_uri)
            granted = SCOPES if tokens.scopes is None else tokens.scopes
            missing = [x for x in REQUIRED_SCOPES if x not in granted]
            if missing:
                return self._problem(f"The bot needs all the permissions Kick lists. Missing: {', '.join(missing)}")
            user = await self.api.current_user(tokens.access_token)
        except KickError as e:
            logger.warning(f"The Kick login of {login.town} didn't work: {e}")
            return self._problem(f"The login didn't work: {e}", 502)
        if user.user_id != login.kick_user_id:
            logger.warning(
                f"That Kick login was for {user.name} (user id {user.user_id}), not {login.town} "
                f"(user id {login.kick_user_id}), so it wasn't kept"
            )
            return self._problem(
                f"You logged in as {user.name} (user id {user.user_id}), but {login.town} is user id "
                f"{login.kick_user_id}. Log out of Kick, log in as {login.town}'s channel, and try again."
            )
        await login.log_in(tokens, user)
        optional = [x for x in SCOPES if x not in granted]
        if optional:
            logger.warning(f"The Kick login of {login.town} works, but without {', '.join(optional)}")
        logger.info(f"Saved the Kick login of {login.town} ({user.name})")
        waiting.done.set()
        left = [w.login.town for w in self._waiting.values() if not w.done.is_set()]
        more = f'<p>Still to do: <a href="/">{html.escape(", ".join(left))}</a></p>' if left else ""
        return self._page("Logged in", f"<p>{html.escape(login.town)} is ready. You can close this page.</p>{more}")
