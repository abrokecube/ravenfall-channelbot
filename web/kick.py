"""`POST /kick/webhook`: chat and other events from Kick, passed on to the bot (docs/kick.md).

Anyone can post here, so a request goes through the cheap checks first: its headers, how many bad
requests its address sent lately, its size. Only then its signature is checked, with Kick's public
key, which is fetched again when a signature doesn't fit (Kick may have a new one) but at most once
a minute. What passes goes to `PushListener.deliver()`.

Kick stops sending after a day of failures, so an event that's fine but too old, or a repeat, is
still answered with a 200.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import time
from collections import OrderedDict, deque
from typing import Any, Awaitable, Callable

from aiohttp import web
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from bot.kick.api import KickApi, KickError
from bot.kick.events import CHAT_EVENT, CHAT_MAX_AGE_S, EVENT_MAX_AGE_S, SOURCE, happened_at, max_age, parse_time

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/kick/webhook"
MAX_BODY_BYTES = 64 << 10
BODY_TIMEOUT_S = 5.0
MAX_IN_FLIGHT = 128
MAX_IN_FLIGHT_PER_IP = 32
# Bad requests from one address in a minute before it's turned away unread
MAX_BAD_PER_MINUTE = 30
MAX_BAD_ADDRESSES = 10_000
# Kick's clock against ours
FUTURE_SLACK_S = 300.0
KEY_REFETCH_S = 60.0
KEY_FIRST_RETRY_S = 10.0
MIN_KEY_BITS = 2048
WARN_EVERY_S = 600.0
# Longer than an event of that kind is accepted, so a repeat never gets through
REMEMBER_CHAT_S = 2 * (CHAT_MAX_AGE_S + FUTURE_SLACK_S)
REMEMBER_EVENT_S = EVENT_MAX_AGE_S + 2 * FUTURE_SLACK_S
MAX_REMEMBERED = 50_000

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_KIND_RE = re.compile(r"^[a-z][a-z0-9._]{2,63}$")
_VERSION_RE = re.compile(r"^[0-9]{1,4}$")

# (event, when it's too old, whether it matters if it's lost) -> False if there's no room
Deliver = Callable[..., bool]


class PublicKey:
    """Kick's public key, fetched when it's needed."""

    def __init__(self, fetch: Callable[[], Awaitable[bytes]] | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self._fetch = fetch or KickApi().public_key
        self._clock = clock
        self._key: rsa.RSAPublicKey | None = None
        self._fetched_at = float("-inf")  # tried to
        self._lock = asyncio.Lock()

    async def verify(self, signature: bytes, signed: bytes) -> bool | None:
        """Whether Kick signed it, None when there's no key to tell."""
        key = self._key
        if key is None:
            await self._refresh(KEY_FIRST_RETRY_S)
            key = self._key
            if key is None:
                return None
        if self._fits(key, signature, signed):
            return True
        await self._refresh(KEY_REFETCH_S)
        return self._key is not key and self._fits(self._key, signature, signed)

    @staticmethod
    def _fits(key: rsa.RSAPublicKey, signature: bytes, signed: bytes) -> bool:
        try:
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature:
            return False
        return True

    async def _refresh(self, min_interval: float) -> None:
        # Requests that come while it's being fetched wait here for the new key
        async with self._lock:
            if self._clock() - self._fetched_at < min_interval:
                return
            self._fetched_at = self._clock()
            try:
                key = load_pem_public_key(await self._fetch())
            except KickError as e:
                logger.warning("Couldn't get Kick's public key: %s", e)
                return
            except ValueError:
                logger.warning("Kick's public key can't be read")
                return
            if not isinstance(key, rsa.RSAPublicKey) or key.key_size < MIN_KEY_BITS:
                logger.warning("Kick's public key isn't an RSA key of at least %d bits", MIN_KEY_BITS)
                return
            if self._key is None or key.public_numbers() != self._key.public_numbers():
                logger.info("Got Kick's public key")
                self._key = key


class _BadRequests:
    """How many bad requests each address sent in the last minute."""

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._times: OrderedDict[str, deque[float]] = OrderedDict()

    def add(self, ip: str) -> None:
        times = self._times.setdefault(ip, deque(maxlen=MAX_BAD_PER_MINUTE))
        times.append(self._clock())
        self._times.move_to_end(ip)
        while len(self._times) > MAX_BAD_ADDRESSES:
            self._times.popitem(last=False)

    def too_many(self, ip: str) -> bool:
        times = self._times.get(ip)
        return times is not None and len(times) >= MAX_BAD_PER_MINUTE and self._clock() - times[0] < 60


class _Remembered:
    """The events of the last while."""

    def __init__(self, seconds: float, clock: Callable[[], float]):
        self._seconds = seconds
        self._clock = clock
        self._ids: OrderedDict[str, float] = OrderedDict()

    def __contains__(self, event_id: str) -> bool:
        return event_id in self._ids

    def add(self, event_id: str) -> None:
        now = self._clock()
        self._ids[event_id] = now
        while self._ids:
            oldest = next(iter(self._ids))
            if len(self._ids) <= MAX_REMEMBERED and now - self._ids[oldest] < self._seconds:
                break
            del self._ids[oldest]


class KickWebhook:
    """The webhook's handler. One per site."""

    def __init__(self, deliver: Deliver, *, fetch_key: Callable[[], Awaitable[bytes]] | None = None,
                 wall_clock: Callable[[], float] = time.time, clock: Callable[[], float] = time.monotonic):
        self._deliver = deliver
        self._now = wall_clock
        self._clock = clock
        self.key = PublicKey(fetch_key, clock)
        self._bad = _BadRequests(clock)
        self._chat_seen = _Remembered(REMEMBER_CHAT_S, clock)
        self._events_seen = _Remembered(REMEMBER_EVENT_S, clock)
        self._in_flight: dict[str, int] = {}
        self._warned: dict[str, float] = {}

    def _warn(self, kind: str, text: str) -> None:
        """Logs a warning, one of a kind at most every ten minutes: anyone can cause some of them."""
        now = self._clock()
        if now - self._warned.get(kind, float("-inf")) >= WARN_EVERY_S:
            self._warned[kind] = now
            logger.warning(text)

    async def handle(self, request: web.Request, ip: str) -> web.Response:
        if self._bad.too_many(ip):
            return web.Response(status=429, text="Too many bad requests", headers={"Retry-After": "60"})
        if (
            self._in_flight.get(ip, 0) >= MAX_IN_FLIGHT_PER_IP
            or sum(self._in_flight.values()) >= MAX_IN_FLIGHT
        ):
            return web.Response(status=503, text="Busy", headers={"Retry-After": "5"})
        self._in_flight[ip] = self._in_flight.get(ip, 0) + 1
        try:
            status, text = await self._handle(request)
        finally:
            left = self._in_flight[ip] - 1
            if left:
                self._in_flight[ip] = left
            else:
                del self._in_flight[ip]
        if 400 <= status < 500:
            self._bad.add(ip)
        return web.Response(status=status, text=text)

    async def _handle(self, request: web.Request) -> tuple[int, str]:
        headers = request.headers
        event_id = headers.get("Kick-Event-Message-Id", "")
        stamp = headers.get("Kick-Event-Message-Timestamp", "")
        kind, version = headers.get("Kick-Event-Type", ""), headers.get("Kick-Event-Version", "")
        sent_at = parse_time(stamp)
        if not _ID_RE.match(event_id) or not _KIND_RE.match(kind) or not _VERSION_RE.match(version) or sent_at is None:
            return 400, "Not a Kick event"
        try:
            signature = base64.b64decode(headers.get("Kick-Event-Signature", ""), validate=True)
        except (binascii.Error, ValueError):
            signature = b""
        if not MIN_KEY_BITS // 8 <= len(signature) <= 1024:
            return 400, "Bad signature"
        if (request.content_length or 0) > MAX_BODY_BYTES:
            return 413, "Too large"
        body = bytearray()
        try:
            async with asyncio.timeout(BODY_TIMEOUT_S):
                async for chunk in request.content.iter_chunked(16 << 10):
                    body += chunk
                    if len(body) > MAX_BODY_BYTES:
                        return 413, "Too large"
        except asyncio.TimeoutError:
            return 408, "Too slow"

        # The headers as they were sent, not as they were parsed
        good = await self.key.verify(signature, f"{event_id}.{stamp}.".encode() + body)
        if good is None:
            self._warn("key", "Can't check Kick's events without its public key, so they're refused for now")
            return 503, "Try again later"
        if not good:
            self._warn("signature", "Refused a webhook request that Kick didn't sign")
            return 401, "Bad signature"

        # From here on it's from Kick
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            self._warn("body", f"Kick sent a {kind} event that isn't a JSON object")
            return 200, "Ignored"
        seen = self._chat_seen if kind == CHAT_EVENT else self._events_seen
        if event_id in seen:
            return 200, "Seen"
        now = self._now()
        happened = happened_at(kind, sent_at, payload)
        if sent_at - now > FUTURE_SLACK_S:
            self._warn("future", f"Kick's event is {sent_at - now:.0f} s in the future: this computer's clock is wrong")
        # A clock that's behind must not keep old chat alive
        expires_at = min(happened, now) + max_age(kind)
        if expires_at < now:
            self._warn("late", f"Dropping {kind} events that come {now - happened:.0f} s late. "
                               "If this goes on, check this computer's clock")
            return 200, "Too late"
        event = {"source": SOURCE, "id": event_id, "kind": kind, "version": version, "at": sent_at, "payload": payload}
        if not self._deliver(event, expires_at=expires_at, keep=kind != CHAT_EVENT):
            self._warn("full", "Too many Kick events are waiting for the bot, refusing more")
            return 503, "Try again later"
        seen.add(event_id)
        return 200, "OK"


def kick_webhook(settings: Any, deliver: Deliver) -> KickWebhook | None:
    """The site's webhook, None unless `KICK_ENABLED=1`."""
    if not settings.kick_enabled:
        return None
    if not settings.site_push_token:
        logger.warning("KICK_ENABLED is on but SITE_PUSH_TOKEN isn't set: Kick's events can't reach the bot")
    return KickWebhook(deliver)
