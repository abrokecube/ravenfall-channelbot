"""Each channel's messages to Kick, one at a time and not too fast."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Awaitable, Callable

from bot.kick.api import KickApi, KickError, KickForbidden, KickRateLimited, KickTokenRefused, KickUnavailable
from bot.kick.auth import ChannelLogin, KickLoginNeeded
from bot.kick.text import split_message

logger = logging.getLogger(__name__)

# Kick doesn't publish its limit. These are the official RavenBot's
INTERVAL_S = 1.1
RATE_LIMITED_S = 5.0
MAX_QUEUED = 50  # messages, after splitting
MAX_AGE_S = 120.0  # nobody wants an older answer
RETRY_FIRST_S = 2.0
# After so many refusals in a row (a ban, a login without rights) the channel counts as one the bot
# can't write in, for a while. One can be about the message.
REFUSALS = 2
REFUSED_S = 600.0


class SendStatus(Enum):
    SENT = "sent"
    FAILED = "failed"  # not posted
    NO_LOGIN = "no login"  # not posted: someone has to log in to the channel
    DROPPED = "dropped"  # not posted: the queue was full, or it waited too long
    UNKNOWN = "unknown"  # may have been posted. Never sent again


@dataclass(frozen=True)
class SendResult:
    """What became of a message. A long one is several; `message_ids` are those Kick posted, which can
    be some of them also when the rest didn't make it."""

    status: SendStatus
    message_ids: tuple[str, ...] = ()
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status is SendStatus.SENT


@dataclass(eq=False)
class _Job:
    parts: list[str]
    reply_to: str | None
    deadline: float
    done: asyncio.Future[SendResult]
    message_ids: list[str] = field(default_factory=list)
    posting: bool = False  # Kick is being asked right now


class _NotPosted(Exception):
    def __init__(self, status: SendStatus, error: str):
        super().__init__(error)
        self.status = status


class ChannelSender:
    """A channel's queue. `run` posts what `send` puts in; both on the main loop."""

    def __init__(self, api: KickApi, login: ChannelLogin, *,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
                 on_sent: Callable[[str], None] = lambda _message_id: None):
        self.api = api
        self.login = login
        self._clock = clock
        self._sleep = sleep
        self._on_sent = on_sent
        self._jobs: deque[_Job] = deque()
        self._queued = 0
        self._wake = asyncio.Event()
        self._not_before = float("-inf")
        self._closed = False
        self._refusals = 0
        self._refused_at = float("-inf")
        self.posting = ""  # the text Kick is being asked to post right now

    @property
    def refused(self) -> bool:
        """Whether Kick lately refused what the bot says here, whatever it said. From any thread."""
        return self._refusals >= REFUSALS and self._clock() - self._refused_at < REFUSED_S

    def _note_refusal(self) -> None:
        self._refusals += 1
        self._refused_at = self._clock()

    async def send(self, text: str, reply_to: str | None = None) -> SendResult:
        """Queues a message and waits for what becomes of it. Cancelling takes back what isn't posted yet."""
        parts = split_message(text)
        if not parts:
            return SendResult(SendStatus.FAILED, error="there's nothing to send")
        if self._closed:
            return SendResult(SendStatus.FAILED, error="the bot is stopping")
        if self._queued + len(parts) > MAX_QUEUED:
            logger.warning(f"{self.login.town}: dropped a message to Kick, {self._queued} are waiting")
            return SendResult(SendStatus.DROPPED, error="too many messages are waiting")
        job = _Job(parts, reply_to, self._clock() + MAX_AGE_S, asyncio.get_running_loop().create_future())
        self._jobs.append(job)
        self._queued += len(parts)
        self._wake.set()
        return await job.done

    async def run(self) -> None:
        while True:
            while not self._jobs:
                self._wake.clear()
                await self._wake.wait()
            job = self._jobs.popleft()
            try:
                result = await self._post(job)
            except asyncio.CancelledError:
                status = SendStatus.UNKNOWN if job.posting else SendStatus.FAILED
                result = SendResult(status, tuple(job.message_ids), "the bot is stopping")
                raise
            except Exception as e:
                logger.exception(f"{self.login.town}: sending to Kick failed")
                result = SendResult(SendStatus.UNKNOWN, tuple(job.message_ids), type(e).__name__)
            finally:
                self._queued -= len(job.parts)
                if not job.done.done():
                    job.done.set_result(result)
            if not result.ok and not job.done.cancelled():
                # A missing login is logged once, where it's asked for
                level = logging.DEBUG if result.status is SendStatus.NO_LOGIN else logging.WARNING
                logger.log(level, f"{self.login.town}: a message to Kick was not sent ({result.status.value}): {result.error}")

    def close(self) -> None:
        """Refuses what's still waiting. Call it once `run` has stopped."""
        self._closed = True
        while self._jobs:
            job = self._jobs.popleft()
            self._queued -= len(job.parts)
            if not job.done.done():
                job.done.set_result(SendResult(SendStatus.FAILED, error="the bot is stopping"))

    async def _post(self, job: _Job) -> SendResult:
        try:
            for i, part in enumerate(job.parts):
                message_id = await self._post_part(job, part, job.reply_to if i == 0 else None)
                job.posting = False
                job.message_ids.append(message_id)
                if message_id:
                    self._on_sent(message_id)
        except _NotPosted as e:
            return SendResult(e.status, tuple(job.message_ids), str(e))
        return SendResult(SendStatus.SENT, tuple(job.message_ids))

    async def _post_part(self, job: _Job, text: str, reply_to: str | None) -> str:
        """Posts one message. It's only tried again when Kick can't have posted it."""
        rejected: str | None = None
        delay = RETRY_FIRST_S
        while True:
            await self._wait_for_turn(job)
            try:
                token = await self.login.token(rejected)
            except KickLoginNeeded as e:
                raise _NotPosted(SendStatus.NO_LOGIN, str(e)) from None
            except (KickUnavailable, KickRateLimited) as e:
                logger.info(f"{self.login.town}: waiting to send to Kick: {e}")
                self._hold(getattr(e, "retry_after", None) or delay)
                delay *= 2
                continue
            except KickError as e:
                raise _NotPosted(SendStatus.FAILED, str(e)) from None
            if job.done.cancelled():  # while the token was refreshed
                raise _NotPosted(SendStatus.DROPPED, "nobody is waiting for it any more")
            self._hold(INTERVAL_S)
            job.posting = True
            self.posting = text
            try:
                message_id = await self.api.send_chat(token, text, reply_to)
                self._refusals = 0
                return message_id
            except KickRateLimited as e:
                wait = RATE_LIMITED_S if e.retry_after is None else max(e.retry_after, INTERVAL_S)
                logger.warning(f"{self.login.town}: Kick says we send too fast, waiting {wait:.0f} s")
                self._hold(wait)
            except KickTokenRefused as e:
                if rejected is not None:
                    self._note_refusal()
                    raise _NotPosted(SendStatus.FAILED, str(e)) from None
                rejected = token
            except KickUnavailable as e:
                if e.may_have_worked:
                    raise _NotPosted(SendStatus.UNKNOWN, str(e)) from None
                self._hold(delay)
                delay *= 2
            except KickForbidden as e:
                self._note_refusal()
                raise _NotPosted(SendStatus.FAILED, str(e)) from None
            except KickError as e:
                raise _NotPosted(SendStatus.FAILED, str(e)) from None
            finally:
                self.posting = ""
            job.posting = False

    def _hold(self, seconds: float) -> None:
        """Posts nothing in this channel for so long."""
        self._not_before = max(self._not_before, self._clock() + seconds)

    async def _wait_for_turn(self, job: _Job) -> None:
        while True:
            if job.done.cancelled():
                raise _NotPosted(SendStatus.DROPPED, "nobody is waiting for it any more")
            now = self._clock()
            if max(now, self._not_before) > job.deadline:
                raise _NotPosted(SendStatus.DROPPED, "Kick couldn't take it in time")
            if now >= self._not_before:
                return
            await self._sleep(self._not_before - now)
