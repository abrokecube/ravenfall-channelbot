"""Kick's public API and login server over HTTP.

Every failure is a `KickError` whose message is safe to log: no tokens, codes or secrets. They're
raised `from None`, because aiohttp's own errors hold the request with its headers.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import aiohttp

from bot.clients.session import get_session

API_URL = "https://api.kick.com"
LOGIN_URL = "https://id.kick.com"
TIMEOUT = aiohttp.ClientTimeout(total=20, connect=10)
MAX_RESPONSE_BYTES = 1 << 20
DEFAULT_TOKEN_LIFE_S = 3600


class KickError(Exception):
    """A call to Kick didn't work; the message says why."""


class KickUnavailable(KickError):
    """Kick didn't answer, or not sensibly. `may_have_worked`: it may have done what was asked anyway."""

    def __init__(self, message: str, *, may_have_worked: bool = True):
        super().__init__(message)
        self.may_have_worked = may_have_worked


class KickRateLimited(KickError):
    """Too many requests: this one did nothing. `retry_after` is in seconds, if Kick said."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class KickTokenRefused(KickError):
    """The access token isn't good (any more)."""


class KickLoginRefused(KickError):
    """The refresh token (or a login's code) isn't good: only a new login helps."""


class KickAppRefused(KickError):
    """Kick doesn't accept KICK_CLIENT_ID and KICK_CLIENT_SECRET."""


@dataclass(frozen=True)
class Tokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False, default="")
    expires_in: int = DEFAULT_TOKEN_LIFE_S
    # None when Kick didn't say, which means what was asked for
    scopes: tuple[str, ...] | None = None


@dataclass(frozen=True)
class KickUser:
    user_id: str
    name: str


@dataclass(frozen=True)
class Subscription:
    id: str
    event: str
    version: int
    broadcaster_user_id: str
    method: str


@dataclass(frozen=True)
class _Response:
    status: int
    body: Any  # the JSON, None if it wasn't any
    retry_after: float | None


def _retry_after(value: str | None) -> float | None:
    """The header's seconds or date, as seconds from now."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return None


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class KickApi:
    """The calls the bot makes. Safe to use from any event loop."""

    def __init__(self, client_id: str = "", client_secret: str = "", *,
                 api_url: str = API_URL, login_url: str = LOGIN_URL):
        self.client_id = client_id
        self._client_secret = client_secret
        self.api_url = api_url.rstrip("/")
        self.login_url = login_url.rstrip("/")

    async def _request(self, method: str, url: str, **kwargs: Any) -> _Response:
        try:
            async with get_session().request(
                method, url, timeout=TIMEOUT, allow_redirects=False, **kwargs,
            ) as response:
                raw = bytearray()
                async for chunk in response.content.iter_chunked(1 << 16):
                    raw += chunk
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise KickUnavailable("Kick's answer was too long")
                status, retry_after = response.status, _retry_after(response.headers.get("Retry-After"))
        except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError) as e:
            raise KickUnavailable(f"can't connect to Kick ({type(e).__name__})", may_have_worked=False) from None
        except asyncio.TimeoutError:
            raise KickUnavailable("Kick took too long to answer") from None
        except (aiohttp.ClientError, OSError) as e:
            raise KickUnavailable(f"the connection to Kick failed ({type(e).__name__})") from None
        try:
            body = json.loads(raw) if raw else None
        except (ValueError, RecursionError):
            body = None
        return _Response(status, body, retry_after)

    def _reason(self, response: _Response, secrets: Iterable[str]) -> str:
        """What Kick said, short and without the secrets it may repeat."""
        body = response.body if isinstance(response.body, dict) else {}
        text = str(body.get("error_description") or body.get("error") or body.get("message") or "")
        for secret in (self._client_secret, *secrets):
            if secret:
                text = text.replace(secret, "...")
        text = " ".join(text.split())[:200]
        return f"HTTP {response.status}" + (f": {text}" if text else "")

    def _checked(self, response: _Response, token: str = "") -> Any:
        """The answer's body, or the error it stands for."""
        if 200 <= response.status < 300:
            return response.body
        reason = self._reason(response, (token,))
        if response.status == 429:
            raise KickRateLimited(f"too many requests ({reason})", response.retry_after)
        if response.status == 401:
            raise KickTokenRefused(f"Kick refused the token ({reason})")
        if response.status >= 500:
            raise KickUnavailable(f"Kick has a problem ({reason})")
        raise KickError(f"Kick refused the request ({reason})")

    async def _call(self, method: str, path: str, token: str, **kwargs: Any) -> Any:
        response = await self._request(
            method, f"{self.api_url}{path}", headers={"Authorization": f"Bearer {token}"}, **kwargs,
        )
        return self._checked(response, token)

    # Logins

    def authorize_url(self, redirect_uri: str, scopes: Iterable[str], state: str, challenge: str) -> str:
        params = [("response_type", "code"), ("client_id", self.client_id)]
        if urlsplit(redirect_uri).hostname == "127.0.0.1":
            # Kick's page turns the first 127.0.0.1 in the address into localhost, so give it one to spend
            params.append(("redirect", "127.0.0.1"))
        params += [
            ("redirect_uri", redirect_uri), ("scope", " ".join(scopes)), ("state", state),
            ("code_challenge", challenge), ("code_challenge_method", "S256"),
        ]
        return f"{self.login_url}/oauth/authorize?{urlencode(params, quote_via=quote)}"

    async def _token(self, secrets: tuple[str, ...] = (), **form: str) -> Tokens:
        response = await self._request("POST", f"{self.login_url}/oauth/token", data={
            **form, "client_id": self.client_id, "client_secret": self._client_secret,
        })
        body = response.body
        if response.status in (400, 401) and isinstance(body, dict):
            reason = self._reason(response, secrets)
            if "client" in str(body.get("error") or "").lower():
                raise KickAppRefused(f"Kick refused the app, check KICK_CLIENT_ID and KICK_CLIENT_SECRET ({reason})")
            raise KickLoginRefused(f"Kick refused the login ({reason})")
        if not 200 <= response.status < 300:
            if response.status == 429:
                raise KickRateLimited("too many requests", response.retry_after)
            # Also a 403 page from the firewall in front of Kick, which says nothing about the login
            raise KickUnavailable(f"Kick's login server didn't answer properly ({self._reason(response, secrets)})")
        if not isinstance(body, dict) or not isinstance(body.get("access_token"), str) or not body["access_token"]:
            raise KickUnavailable("Kick's login server answered without a token")
        scope = body.get("scope")
        return Tokens(
            access_token=body["access_token"],
            refresh_token=body["refresh_token"] if isinstance(body.get("refresh_token"), str) else "",
            expires_in=max(0, _int(body.get("expires_in"), DEFAULT_TOKEN_LIFE_S)),
            scopes=tuple(scope.split()) if isinstance(scope, str) and scope.strip() else None,
        )

    async def exchange_code(self, code: str, verifier: str, redirect_uri: str) -> Tokens:
        """The tokens of a login that just came back from Kick's page."""
        tokens = await self._token(
            (code, verifier), grant_type="authorization_code", code=code, code_verifier=verifier,
            redirect_uri=redirect_uri,
        )
        if not tokens.refresh_token:
            raise KickUnavailable("Kick's login server answered without a refresh token")
        return tokens

    async def refresh(self, refresh_token: str) -> Tokens:
        """New tokens for a saved login. Raises `KickLoginRefused` only if Kick says the login is no good."""
        return await self._token((refresh_token,), grant_type="refresh_token", refresh_token=refresh_token)

    async def app_token(self) -> Tokens:
        try:
            return await self._token(grant_type="client_credentials")
        except KickLoginRefused as e:
            raise KickAppRefused(f"check KICK_CLIENT_ID and KICK_CLIENT_SECRET: {e}") from None

    async def current_user(self, token: str) -> KickUser:
        """Whose token it is."""
        body = await self._call("GET", "/public/v1/users", token)
        users = body.get("data") if isinstance(body, dict) else None
        if not isinstance(users, list) or not users or not isinstance(users[0], dict) or not users[0].get("user_id"):
            raise KickUnavailable("Kick didn't say whose login it is")
        return KickUser(str(users[0]["user_id"]), str(users[0].get("name") or ""))

    # Chat

    async def send_chat(self, token: str, text: str, reply_to: str | None = None) -> str:
        """Posts to the channel the token belongs to, as the bot. Returns the message's id."""
        body: dict[str, Any] = {"type": "bot", "content": text}
        if reply_to:
            body["reply_to_message_id"] = reply_to
        answer = await self._call("POST", "/public/v1/chat", token, json=body)
        data = answer.get("data") if isinstance(answer, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("is_sent"), bool):
            raise KickUnavailable("Kick didn't say whether the message was posted")
        if not data["is_sent"]:
            raise KickError("Kick didn't post the message and didn't say why")
        return str(data.get("message_id") or "")

    # Events

    async def subscriptions(self, app_token: str, broadcaster_user_id: str) -> list[Subscription]:
        answer = await self._call(
            "GET", "/public/v1/events/subscriptions", app_token, params={"broadcaster_user_id": broadcaster_user_id},
        )
        data = answer.get("data") if isinstance(answer, dict) else None
        if data is None and isinstance(answer, dict) and "data" in answer:
            data = []  # how Go writes an empty list
        if not isinstance(data, list):
            raise KickUnavailable("Kick didn't say what the app is subscribed to")
        return [
            Subscription(
                id=str(x.get("id") or ""), event=str(x.get("event") or ""), version=_int(x.get("version"), 1),
                broadcaster_user_id=str(x.get("broadcaster_user_id") or ""), method=str(x.get("method") or "webhook"),
            )
            for x in data if isinstance(x, dict)
        ]

    async def subscribe(self, app_token: str, broadcaster_user_id: str, events: list[tuple[str, int]]) -> None:
        """Asks for the events, as (name, version). Raises if Kick refuses any of them."""
        answer = await self._call("POST", "/public/v1/events/subscriptions", app_token, json={
            "broadcaster_user_id": int(broadcaster_user_id), "method": "webhook",
            "events": [{"name": name, "version": version} for name, version in events],
        })
        data = answer.get("data") if isinstance(answer, dict) else None
        errors = [f"{x.get('name')}: {x['error']}" for x in data or [] if isinstance(x, dict) and x.get("error")]
        if errors:
            raise KickError(f"Kick refused a subscription ({'; '.join(errors)[:200]})")

    async def public_key(self) -> bytes:
        """The key Kick signs its webhooks with, as PEM."""
        body = self._checked(await self._request("GET", f"{self.api_url}/public/v1/public-key"))
        data = body.get("data") if isinstance(body, dict) else None
        key = data.get("public_key") if isinstance(data, dict) else None
        if not isinstance(key, str) or not key.strip():
            raise KickUnavailable("Kick answered without its public key")
        return key.encode("utf-8")
