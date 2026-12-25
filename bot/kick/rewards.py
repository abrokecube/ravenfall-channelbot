"""Channel rewards on Kick: every redemption handled once, then accepted or refunded.

The handlers are Twitch's (`on_twitch_redeem`), and get a `KickRedemptionEvent`.

A redemption can come by webhook, by the same webhook again and from the list of pending ones, which
is read at the start and every two minutes. It's worth coins or items, so what's done with it goes by
its row in `kick_redemptions` (database/kick_rewards.py) and nothing else:

- Its handler only runs after its row went from NEW to RUNNING, which happens once.
- The handler's decision (accept or reject) is saved first, and Kick is told until it has heard.
- Credits, and a place in the scroll queue, are saved in one transaction with the decision.
- If the bot stopped while a handler ran, the points only go back if nothing can have been given
  (`RedeemRules.refund_after_crash`). Otherwise the redemption stays open on Kick for a person.

Only the app that made a reward can accept and reject its redemptions, so the bot leaves other
rewards alone, also when they have the right title. It never makes one unless told to in chat.
Everything here runs on the bot's main loop.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from bot.commands.decorators import RedeemRules
from bot.commands.enums import Dispatcher, EventSource, UserRole
from bot.commands.event_sources import BaseEventSource
from bot.commands.events import KickRedemptionEvent
from bot.config import ChannelConfig, get_settings
from bot.identity import KickId, current_user_id
from bot.kick.api import (
    MAX_REWARD_DESCRIPTION, MAX_REWARD_TITLE, MAX_SETTLED_AT_ONCE, MIN_REWARD_COST, KickError, KickRateLimited,
    KickTokenRefused, KickUnavailable, Redemption, Reward,
)
from bot.kick.auth import KickLoginNeeded
from bot.kick.events import REDEMPTION_EVENT
from bot.kick.receiver import KickEvent
from database import kick_rewards as db
from database.models import KickRedemption
from database.session import get_async_session
from database.utils import get_scroll_queue

if TYPE_CHECKING:
    from bot.commands.dispatchers import TwitchRedeemDispatcher
    from bot.commands.event_manager import EventManager
    from bot.commands.global_context import GlobalContext

logger = logging.getLogger(__name__)

READ_SCOPE, WRITE_SCOPE = "channel:rewards:read", "channel:rewards:write"
STANDARD_REWARDS_PATH = Path(__file__).resolve().parents[2] / "data" / "kick_rewards.yaml"

FIRST_POLL_AFTER = 10.0  # so the towns know what's going on in their games
POLL_EVERY = 120.0
POLL_SOON = 10.0
SETTLE_EVERY = 15.0
RETRY_FIRST, RETRY_MAX = 30.0, 1800.0
MAX_ATTEMPTS = 10  # at telling Kick about one redemption, when it answers but doesn't do it
DB_ATTEMPTS, DB_RETRY = 3, 1.0
STOP_WAIT = 5.0
TELL_STALE_AFTER = 3.0
LOOK_AGAIN_FOR = timedelta(days=14)  # how long open ones are checked for what a person decided

T = TypeVar("T")


class MissingScope(KickError):
    """The town's saved login may not do this."""


class OpenRedemption:
    """A redemption whose handler is running, for `KickRedemptionEvent`. The first decision counts."""

    def __init__(self, row: KickRedemption, decided: Callable[[], None]):
        self.id: str = row.id
        self.reward_id: str = row.reward_id
        self.refundable: bool = row.refundable
        self._decided = decided
        self._decision: tuple[str, str] | None = None
        self._refunded = False

    def __repr__(self) -> str:
        return f"<OpenRedemption {self.id}>"

    async def accept(self, note: str = "") -> bool:
        """The user got something. False if it was decided before."""
        return await self._decide(db.ACCEPT, note)

    async def reject(self, note: str = "") -> bool:
        """Gives the points back, and says whether they do go back: not if the user already got
        something, or if Kick accepted the redemption by itself."""
        await self._decide(db.REJECT, note)
        return self._refunded

    async def leave_open(self, note: str) -> None:
        """Leaves it pending on Kick, for a person to accept or reject."""
        await self._decide(db.OPEN, note)

    async def accept_in(self, session: AsyncSession) -> None:
        """Accepts it in the transaction that gives the user what they paid for: both happen or neither.

        Raises:
            AlreadyDecided: Don't give anything.
        """
        await self._move_in(session, db.ACCEPT)

    async def queue_in(self, session: AsyncSession) -> None:
        """Hands it over to the scroll queue, in the transaction that saves the queue with its scroll.

        Raises:
            AlreadyDecided: The scroll must not be queued.
        """
        await self._move_in(session, db.QUEUED)

    async def _move_in(self, session: AsyncSession, state: str) -> None:
        if self._decision is not None or not await db.move(session, self.id, db.RUNNING, state):
            raise db.AlreadyDecided(f"redemption {self.id} has been settled")

    async def _decide(self, state: str, note: str) -> bool:
        # A decision the database didn't take stays the decision: the user has their coins by then
        if self._decision is None:
            self._decision = (state, note)
        wanted, note = self._decision
        for attempt in range(1, DB_ATTEMPTS + 1):
            try:
                async with get_async_session() as session:
                    step = db.refund(session, self.id, db.RUNNING, note) if wanted == db.REJECT else (
                        db.move(session, self.id, db.RUNNING, wanted, note))
                    done = await step
                break
            except SQLAlchemyError as e:
                if attempt == DB_ATTEMPTS:
                    raise
                logger.warning(f"Couldn't save what came of redemption {self.id}, trying again: {type(e).__name__}")
                await asyncio.sleep(DB_RETRY)
        if done:
            self._refunded = wanted == db.REJECT
            self._decided()
        return done and wanted == state

    async def finish(self) -> None:
        """After the handler: one that decided nothing has fulfilled it."""
        await self._decide(db.ACCEPT, "")
        self._decided()  # also for what `accept_in` decided


@dataclass(eq=False)
class _Town:
    config: ChannelConfig
    look: asyncio.Event = field(default_factory=asyncio.Event)  # for pending redemptions, now
    problem: str = ""
    retry: float = RETRY_FIRST
    retry_at: float = 0.0  # time.monotonic() before which Kick isn't told anything
    stale: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.config.channel_id

    @property
    def name(self) -> str:
        return self.config.channel_name.lower()


class KickRewards:
    """`global_ctx.kick_rewards`. Handles nothing until `start()`; the commands work without it."""

    def __init__(self, global_ctx: GlobalContext, event_manager: EventManager, channels: list[ChannelConfig]):
        self.global_ctx = global_ctx
        self.event_manager = event_manager
        self._channels = channels
        self._towns: dict[str, _Town] = {}
        self._source = BaseEventSource()
        self._source.event_platform = EventSource.Kick
        self._active: set[str] = set()  # redemptions this process is working on
        self._lanes: defaultdict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)
        self._loops: list[asyncio.Task[None]] = []
        self._running: set[asyncio.Task[None]] = set()
        self._timers: set[asyncio.TimerHandle] = set()
        self._wake = asyncio.Event()
        self._logged: set[tuple[str, str]] = set()
        self._remove_listener: Callable[[], None] | None = None

    @property
    def dispatcher(self) -> TwitchRedeemDispatcher:
        return self.event_manager.dispatchers[Dispatcher.TwitchRedeem]

    # --- start and stop ---

    def start(self) -> None:
        """Begins with the towns that use rewards. Call it once Kick was started; without Kick it does nothing."""
        kick = self.global_ctx.kick
        for config in self._channels:
            if config.channel_points_redeems and kick is not None and kick.has_town(config.channel_id):
                self._towns[config.channel_id] = _Town(config)
        if not self._towns:
            return
        self.event_manager.add_event_source(self._source)
        self._remove_listener = kick.add_event_listener(REDEMPTION_EVENT, self._on_event)
        for town in self._towns.values():
            self._loops.append(asyncio.create_task(self._keep_looking(town), name=f"kick-rewards-{town.name}"))
        self._loops.append(asyncio.create_task(self._keep_settling(), name="kick-rewards-settle"))
        logger.info(f"Kick rewards are on for {', '.join(x.name for x in self._towns.values())}")

    async def stop(self) -> None:
        """Lets what's running finish for a few seconds. The rest is sorted out at the next start."""
        if self._remove_listener is not None:
            self._remove_listener()
            self._remove_listener = None
            self.event_manager.remove_event_source(self._source)
        for timer in self._timers:
            timer.cancel()
        for task in self._loops:
            task.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)
        self._loops.clear()
        if self._running:
            await asyncio.wait(set(self._running), timeout=STOP_WAIT)
        for task in self._running:
            task.cancel()
        await asyncio.gather(*self._running, return_exceptions=True)
        self._towns.clear()

    # --- helpers ---

    async def _call(self, channel_id: str, call: Callable[[str], Awaitable[T]], *, write: bool = True) -> T:
        """Calls Kick with the town's own login, once more with a new token if Kick refuses it."""
        kick = self.global_ctx.kick
        login = kick.login_of(channel_id) if kick is not None else None
        if login is None:
            raise KickError("this town isn't connected to Kick")
        token = await login.token()
        if WRITE_SCOPE not in login.scopes and (write or READ_SCOPE not in login.scopes):
            raise MissingScope(
                f"the saved Kick login of {login.town} may not manage channel rewards ({WRITE_SCOPE} is missing). "
                "Someone has to log in to it again: docs/kick.md, Rewards"
            )
        try:
            return await call(token)
        except KickTokenRefused:
            return await call(await login.token(rejected=token))

    def _say(self, channel_id: str, text: str) -> None:
        self.global_ctx.kick.send_soon(channel_id, text)

    def _ask_for_help(self, row: KickRedemption, problem: str) -> None:
        """Something only a person can sort out."""
        logger.error(f"Redemption {row.id} ({row.title!r} by {row.login}, channel {row.channel_id}) needs a person: {problem}")
        self._say(row.channel_id, (
            f"@{get_settings().owner_twitch_username} {problem} Please check @{row.login}'s \"{row.title}\", and "
            "accept or reject it in Kick's reward queue if it's still there."
        ))

    def _once(self, town: _Town, what: str, level: int, text: str) -> bool:
        """Logs something about a town's reward the first time only. Whether it was."""
        if (town.id, what) in self._logged:
            return False
        self._logged.add((town.id, what))
        logger.log(level, f"[{town.name}] {text}")
        return True

    def _problem(self, town: _Town, error: KickError) -> None:
        if town.problem != str(error):
            logger.warning(f"{town.name}'s Kick rewards: {error}. Trying again")
        town.problem = str(error)

    def _later(self, seconds: float, call: Callable[[], None]) -> None:
        def run() -> None:
            self._timers.discard(timer)
            call()
        timer = asyncio.get_running_loop().call_later(seconds, run)
        self._timers.add(timer)

    def _rules(self, title: str) -> tuple[str, RedeemRules] | None:
        """The lane and rules of the handler of a reward, None if nothing handles it."""
        listeners = self.dispatcher.handlers_for(title)
        if not listeners:
            return None
        func = listeners[0].func
        rules = getattr(func, "_redeem_rules", RedeemRules())
        return rules.lane or func.__name__, rules

    # --- finding out about redemptions ---

    async def _on_event(self, event: KickEvent) -> None:
        """A webhook. Kick is asked about the redemption: this says nothing about whose reward it is."""
        town = self._towns.get(event.channel_id)
        if town is None:
            return
        redemption_id, status = event.payload.get("id"), str(event.payload.get("status") or "").lower()
        if not isinstance(redemption_id, str) or not redemption_id:
            logger.warning(f"[{town.name}] Kick sent a redemption without an id")
            return
        async with get_async_session() as session:
            row = await db.get(session, redemption_id)
        if row is not None:
            await self._decided_on_kick(town, row, status)
            return
        if status not in ("pending", "accepted"):
            return
        try:
            found = await self._call(
                town.id, lambda token: self.global_ctx.kick.api.redemptions(token, ids=[redemption_id]), write=False)
        except KickError as e:
            if status != "pending":
                raise  # it isn't in the list of pending ones, so the site has to send it again
            self._problem(town, e)
            found = []
        redemption = next((x for x in found if x.id == redemption_id), None)
        if redemption is None:
            self._later(POLL_SOON, town.look.set)
            return
        redeemer = event.payload.get("redeemer")
        name = str(redeemer.get("username") or "") if isinstance(redeemer, dict) else ""
        await self._consider(town, redemption, name, by_webhook=True)

    async def _keep_looking(self, town: _Town) -> None:
        delay = FIRST_POLL_AFTER
        failures = 0
        while True:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(town.look.wait(), delay)
            town.look.clear()
            delay = POLL_EVERY
            try:
                await self.look(town.id)
                failures = 0
                if town.problem:
                    logger.info(f"{town.name}'s Kick rewards work again")
                    town.problem = ""
            except KickError as e:
                self._problem(town, e)
                delay = max(min(POLL_EVERY * 2 ** failures, RETRY_MAX), getattr(e, "retry_after", None) or 0)
                failures += 1
            except Exception:
                logger.exception(f"Reading {town.name}'s Kick redemptions failed")

    async def look(self, channel_id: str) -> None:
        """Takes up what the bot left behind and what's pending on Kick."""
        town = self._towns[channel_id]
        await self._take_up(town)
        pending = await self._call(
            town.id, lambda token: self.global_ctx.kick.api.redemptions(token, status="pending"), write=False)
        async with get_async_session() as session:
            known = await db.known(session, [x.id for x in pending])
        for redemption in sorted(pending, key=lambda x: (x.redeemed_at or 0, x.id)):
            if redemption.id not in known:
                try:
                    await self._consider(town, redemption)
                except KickError:
                    raise
                except Exception:
                    logger.exception(f"[{town.name}] couldn't take redemption {redemption.id}, trying again later")
        await self._look_at_open(town, {x.id for x in pending})

    async def _consider(self, town: _Town, redemption: Redemption, name: str = "", *, by_webhook: bool = False) -> None:
        """Starts on a redemption the bot hasn't seen, if it's one for the bot."""
        if redemption.id in self._active:
            return
        self._active.add(redemption.id)  # before the first await: the webhook and the list can come together
        started = False
        try:
            started = await self._take(town, redemption, name, by_webhook)
        finally:
            if not started:
                self._active.discard(redemption.id)
        if started:
            self._start_on(town, redemption.id)

    async def _take(self, town: _Town, redemption: Redemption, name: str, by_webhook: bool) -> bool:
        title, reward_id = redemption.reward_title, redemption.reward_id
        if self._rules(title) is None:
            self._once(town, f"{reward_id} {title}", logging.INFO, f"nothing handles the Kick reward {title!r}, it's left alone")
            return False
        if not redemption.can_manage:
            new = self._once(town, f"{reward_id} not ours", logging.WARNING, (
                f"the Kick reward {title!r} wasn't made by the bot, so the bot can't accept or refund it and leaves it "
                "alone. Delete it on Kick and make it with !createreward"
            ))
            if new and by_webhook:
                self._say(town.id, (
                    f"@{name} I can't handle \"{title}\", because that reward wasn't made with !createreward. "
                    "A moderator has to refund it."
                ))
            return False
        refundable = redemption.status == "pending"
        if redemption.status == "accepted":
            # By a person while the bot was off, or by Kick because the reward skips the queue
            if not by_webhook or not await self._skips_queue(town, reward_id):
                return False
            self._once(town, f"{reward_id} skips", logging.WARNING, (
                f"the Kick reward {title!r} skips the request queue, so the bot can't refund it when something goes wrong"
            ))
        elif not refundable:
            return False
        kick_id = KickId.try_parse(redemption.kick_user_id)
        if kick_id is None:
            logger.error(f"[{town.name}] Kick doesn't say who redeemed {title!r} (redemption {redemption.id})")
            return False
        identities = self.global_ctx.ravenfall_manager.identities
        known = identities.known(kick_id)
        if not name and (known is None or not known.login):
            name = await self._name_of(town, str(kick_id))
        identity = await identities.resolve(kick_id, login=name.lower() or None, display_name=name or None)
        login = name.lower() or identity.login or ""
        at = redemption.redeemed_at if redemption.redeemed_at is not None else time.time()
        async with get_async_session() as session:
            added = await db.add(
                session, id=redemption.id, channel_id=town.id, reward_id=reward_id, title=title,
                cost=redemption.reward_cost, user_id=str(identity.user_id), login=login,
                display_name=name or identity.display_name or login, text=redemption.text,
                redeemed_at=datetime.fromtimestamp(at, UTC).replace(tzinfo=None), refundable=refundable,
            )
        if added:
            logger.info(f"[{town.name}] {login} redeemed {title!r} for {redemption.reward_cost:,} (redemption {redemption.id})")
        return added

    async def _name_of(self, town: _Town, kick_user_id: str) -> str:
        try:
            names = await self._call(
                town.id, lambda token: self.global_ctx.kick.api.user_names(token, [kick_user_id]), write=False)
        except KickError as e:
            logger.warning(f"[{town.name}] couldn't get the name of Kick user {kick_user_id}: {e}")
            return ""
        return names.get(kick_user_id, "")

    async def _skips_queue(self, town: _Town, reward_id: str) -> bool:
        return any(x.id == reward_id and x.skips_queue for x in await self.rewards(town.id))

    async def _decided_on_kick(self, town: _Town, row: KickRedemption, status: str) -> None:
        """Kick says a redemption the bot knows was accepted or rejected. Usually that was the bot itself."""
        if status not in db.SETTLED or row.id in self._active:
            return
        if row.state == db.OPEN:
            async with get_async_session() as session:
                if await db.move(session, row.id, db.OPEN, status):
                    logger.info(f"[{town.name}] somebody {status} {row.login}'s {row.title!r} on Kick (redemption {row.id})")
        elif row.state == db.QUEUED and status == db.REJECTED:
            channel = self.global_ctx.ravenfall_manager.get_channel(channel_id=town.id)
            if channel is not None and await channel.remove_refunded_scroll(row.id):
                logger.info(f"[{town.name}] {row.login}'s scroll left the queue: somebody refunded it on Kick")

    async def _look_at_open(self, town: _Town, pending: set[str]) -> None:
        """Notices what a person decided on Kick when its webhook didn't come."""
        async with get_async_session() as session:
            rows = await db.in_state(session, town.id, db.QUEUED, db.OPEN)
        rows = [x for x in rows if x.id not in pending and db.utcnow() - x.updated_at < LOOK_AGAIN_FOR]
        for start in range(0, len(rows), MAX_SETTLED_AT_ONCE):
            batch = {x.id: x for x in rows[start:start + MAX_SETTLED_AT_ONCE]}
            found = await self._call(
                town.id, lambda token, ids=list(batch): self.global_ctx.kick.api.redemptions(token, ids=ids), write=False)
            for redemption in found:
                if redemption.id in batch:
                    await self._decided_on_kick(town, batch[redemption.id], redemption.status)

    # --- handling one ---

    def _start_on(self, town: _Town, redemption_id: str) -> None:
        async def run() -> None:
            try:
                await self._handle(town, redemption_id)
            except Exception:
                logger.exception(f"[{town.name}] handling redemption {redemption_id} failed, it's looked at again soon")
            finally:
                self._active.discard(redemption_id)

        task = asyncio.create_task(run(), name=f"kick-redemption-{redemption_id}")
        self._running.add(task)
        task.add_done_callback(self._running.discard)

    async def _handle(self, town: _Town, redemption_id: str) -> None:
        async with get_async_session() as session:
            row = await db.get(session, redemption_id)
        found = self._rules(row.title) if row is not None else None
        if found is None:
            return
        lane, rules = found
        async with self._lanes[town.id, lane]:
            age = (db.utcnow() - row.redeemed_at).total_seconds()
            if rules.max_age is not None and age > rules.max_age:
                await self._refund_stale(town, row, age)
                return
            async with get_async_session() as session:
                if not await db.move(session, row.id, db.NEW, db.RUNNING):
                    return
            redemption = OpenRedemption(row, self._wake.set)
            try:
                await self._source.send_event(self._event(town, row, redemption))
            except Exception as e:
                logger.exception(f"[{town.name}] {row.title!r} couldn't be handled")
                await redemption.reject(f"{type(e).__name__}: {e}")
            await redemption.finish()

    def _event(self, town: _Town, row: KickRedemption, redemption: OpenRedemption) -> KickRedemptionEvent:
        bot_kick_id = KickId.try_parse(get_settings().kick_bot_user_id)
        bot = self.global_ctx.ravenfall_manager.identities.known(bot_kick_id) if bot_kick_id is not None else None
        return KickRedemptionEvent(
            kick=self.global_ctx.kick, data=redemption, id=row.id, text=row.text,
            author_login=row.login, author_name=row.display_name, author_id=current_user_id(row.user_id),
            author_roles={UserRole.USER}, room_name=town.name, room_id=town.id,
            bot_user_login=(bot.login if bot is not None else None) or "",
            bot_user_name=(bot.display_name if bot is not None else None) or "",
            bot_user_id=current_user_id(bot_kick_id.own_user_id) if bot_kick_id is not None else "",
            redeem_name=row.title, redeem_id=row.reward_id, redeem_cost=row.cost,
        )

    async def _refund_stale(self, town: _Town, row: KickRedemption, age: float) -> None:
        note = f"{age / 60:.0f} min old, too late to handle"
        async with get_async_session() as session:
            refunded = await db.refund(session, row.id, db.NEW, note)
        self._wake.set()
        logger.warning(f"[{town.name}] {row.login}'s {row.title!r} is {note}, {'refunded' if refunded else 'nothing done'}")
        if not refunded:
            return
        # After the bot was off there can be many, so they go in one message
        town.stale.append(f"@{row.login} ({row.title})")
        if len(town.stale) == 1:
            self._later(TELL_STALE_AFTER, lambda: self._tell_stale(town))

    def _tell_stale(self, town: _Town) -> None:
        names, town.stale = town.stale, []
        self._say(town.id, f"I couldn't handle these rewards in time, so the points were refunded: {', '.join(names)}")

    # --- after a stop or a crash ---

    async def _take_up(self, town: _Town) -> None:
        """Goes on with what's saved but not being worked on."""
        async with get_async_session() as session:
            rows = await db.in_state(session, town.id, db.NEW, db.RUNNING, db.QUEUED)
        if not rows:
            return
        # Read after the rows: one that's settled meanwhile isn't in its state any more either
        async with get_async_session() as session:
            queue = await get_scroll_queue(session, town.id) or []
        queued = {x.get("reward_redemption_id") for x in queue}
        for row in rows:
            if row.id in self._active:
                continue
            if row.state == db.NEW:
                self._active.add(row.id)
                self._start_on(town, row.id)
            elif row.state == db.QUEUED:
                if row.id not in queued:
                    await self._unclear(row, db.QUEUED, "I lost track of a queued scroll.")
            elif row.id in queued:
                async with get_async_session() as session:
                    await db.move(session, row.id, db.RUNNING, db.QUEUED)
            else:
                await self._interrupted(row)

    async def _interrupted(self, row: KickRedemption) -> None:
        """The bot stopped while the handler ran."""
        found = self._rules(row.title)
        if found is None or not found[1].refund_after_crash:
            await self._unclear(row, db.RUNNING, "I was stopped while handling a reward, and can't tell if they got it.")
            return
        async with get_async_session() as session:
            refunded = await db.refund(session, row.id, db.RUNNING, "the bot stopped before anything was given")
        self._wake.set()
        logger.warning(f"The bot stopped while handling redemption {row.id} ({row.title!r} by {row.login}). Refunded: {refunded}")
        if refunded:
            self._say(row.channel_id, f"@{row.login} I was stopped while handling \"{row.title}\". Your points were refunded.")

    async def _unclear(self, row: KickRedemption, before: str, problem: str) -> None:
        async with get_async_session() as session:
            moved = await db.move(session, row.id, before, db.OPEN, problem)
        if moved:
            self._ask_for_help(row, problem)

    # --- telling Kick ---

    async def _keep_settling(self) -> None:
        purge_at = 0.0
        while True:
            for town in list(self._towns.values()):
                if time.monotonic() < town.retry_at:
                    continue
                try:
                    await self.settle(town.id)
                except Exception:
                    logger.exception(f"Settling {town.name}'s Kick redemptions failed")
            if time.monotonic() >= purge_at:
                purge_at = time.monotonic() + 3600
                try:
                    async with get_async_session() as session:
                        await db.purge(session)
                except Exception:
                    logger.exception("Couldn't purge old Kick redemptions")
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), SETTLE_EVERY)
            self._wake.clear()

    async def settle(self, channel_id: str) -> None:
        """Tells Kick what was decided and it hasn't heard yet. Asking twice does nothing there."""
        town = self._towns[channel_id]
        try:
            clean = True
            for state in (db.REJECT, db.ACCEPT):
                async with get_async_session() as session:
                    rows = await db.in_state(session, town.id, state)
                for start in range(0, len(rows), MAX_SETTLED_AT_ONCE):
                    clean &= await self._settle(town, state, rows[start:start + MAX_SETTLED_AT_ONCE])
        except KickError as e:
            self._problem(town, e)
            self._back_off(town, getattr(e, "retry_after", None))
            return
        if clean:
            town.retry = RETRY_FIRST
        else:
            self._back_off(town)

    def _back_off(self, town: _Town, at_least: float | None = None) -> None:
        town.retry_at = time.monotonic() + max(town.retry, at_least or 0)
        town.retry = min(town.retry * 2, RETRY_MAX)

    async def _settle(self, town: _Town, state: str, rows: list[KickRedemption]) -> bool:
        """Whether Kick took all of them."""
        api = self.global_ctx.kick.api
        call, done = (api.accept_redemptions, db.ACCEPTED) if state == db.ACCEPT else (api.reject_redemptions, db.REJECTED)
        try:
            failed = await self._call(town.id, lambda token: call(token, [x.id for x in rows]))
        except (KickUnavailable, KickRateLimited, KickTokenRefused, KickLoginNeeded, MissingScope):
            raise
        except KickError as e:
            if len(rows) > 1:  # one of them may spoil it for the others
                return all([await self._settle(town, state, [row]) for row in rows])
            failed = {rows[0].id: str(e)}
        clean, settled = True, []
        for row in rows:
            reason = failed.get(row.id)
            if reason is None:
                async with get_async_session() as session:
                    await db.move(session, row.id, state, done)
            elif reason == "NOT_PENDING":
                settled.append(row)
            elif reason in ("NOT_FOUND", "NOT_OWNED"):
                await self._not_settled(row, state, reason)
            else:
                clean = False
                await self._try_later(row, state, reason)
        if settled:
            clean &= await self._settled_already(town, state, done, settled)
        return clean

    async def _settled_already(self, town: _Town, state: str, done: str, rows: list[KickRedemption]) -> bool:
        """A person was faster, or an earlier try worked and its answer got lost."""
        found = {x.id: x.status for x in await self._call(
            town.id, lambda token: self.global_ctx.kick.api.redemptions(token, ids=[x.id for x in rows]), write=False)}
        clean = True
        for row in rows:
            status = found.get(row.id)
            if status not in db.SETTLED:
                clean = False
                await self._try_later(row, state, "Kick says it isn't pending, but not what it is")
                continue
            note = "" if status == done else f"should be {done}, but somebody {status} it on Kick"
            async with get_async_session() as session:
                await db.move(session, row.id, state, status, note)
            if note:
                logger.warning(f"[{town.name}] redemption {row.id} ({row.title!r} by {row.login}) {note}")
        return clean

    async def _try_later(self, row: KickRedemption, state: str, reason: str) -> None:
        if row.attempts + 1 >= MAX_ATTEMPTS:
            await self._not_settled(row, state, reason)
            return
        logger.warning(f"Kick didn't {state} redemption {row.id} ({row.title!r} by {row.login}): {reason}. Trying again")
        async with get_async_session() as session:
            await db.tried(session, row.id)

    async def _not_settled(self, row: KickRedemption, state: str, reason: str) -> None:
        async with get_async_session() as session:
            await db.move(session, row.id, state, db.OPEN, f"Kick didn't {state} it: {reason}")
        self._ask_for_help(row, "I couldn't refund a reward." if state == db.REJECT else
                           "Someone got their reward, but I couldn't mark it as done.")

    # --- setting rewards up ---

    def config_of(self, channel_id: str) -> ChannelConfig | None:
        return next((x for x in self._channels if x.channel_id == str(channel_id)), None)

    async def rewards(self, channel_id: str) -> list[Reward]:
        """A town's rewards, whoever made them. Raises KickError."""
        return await self._call(channel_id, lambda token: self.global_ctx.kick.api.rewards(token), write=False)

    async def create(self, channel_id: str, title: str, cost: int, description: str = "") -> Reward:
        """Makes a reward the bot can handle. Raises KickError, ValueError if Kick wouldn't take it."""
        problem = reward_problem(title, cost, description)
        if problem:
            raise ValueError(problem)
        return await self._call(
            channel_id, lambda token: self.global_ctx.kick.api.create_reward(token, title, cost, description))

    def handles(self, title: str) -> bool:
        """Whether the bot does something when a reward with this title is redeemed."""
        return self._rules(title) is not None


def reward_problem(title: str, cost: int, description: str = "") -> str:
    """Why Kick wouldn't take a reward, "" if it would."""
    if not title.strip():
        return "The reward needs a title."
    if len(title) > MAX_REWARD_TITLE:
        return f"Kick allows {MAX_REWARD_TITLE} characters in a title, and this one has {len(title)}."
    if len(description) > MAX_REWARD_DESCRIPTION:
        return f"Kick allows {MAX_REWARD_DESCRIPTION} characters in a description, and this one has {len(description)}."
    if cost < MIN_REWARD_COST:
        return f"A reward has to cost at least {MIN_REWARD_COST} point."
    return ""


@dataclass(frozen=True)
class StandardReward:
    title: str
    cost: int
    description: str = ""
    # A ChannelConfig setting that must be on for the reward to be any use
    only_with: str = ""


def load_standard_rewards(path: str | Path = STANDARD_REWARDS_PATH) -> list[StandardReward]:
    """The rewards of `!createrewards`. Raises ValueError when the file isn't right."""
    try:
        with open(path, encoding="utf-8") as file:
            data: Any = YAML(typ="safe").load(file)
    except (OSError, UnicodeDecodeError, YAMLError) as e:
        raise ValueError(f"it can't be read ({type(e).__name__})") from e
    if not isinstance(data, list) or not data:
        raise ValueError("it must be a list of rewards")
    found: dict[str, StandardReward] = {}
    for i, raw in enumerate(data, 1):
        if not isinstance(raw, dict) or not isinstance(raw.get("title"), str) or type(raw.get("cost")) is not int:
            raise ValueError(f"reward {i} needs a title and a cost, which is a whole number")
        reward = StandardReward(
            raw["title"].strip(), raw["cost"], str(raw.get("description") or "").strip(), str(raw.get("only_with") or ""))
        problem = reward_problem(reward.title, reward.cost, reward.description)
        if not problem and reward.only_with and reward.only_with not in ChannelConfig.__dataclass_fields__:
            problem = f"There's no setting {reward.only_with}."
        if not problem and same_title(reward.title) in found:
            problem = "It's there twice."
        if problem:
            raise ValueError(f"reward {i} ({reward.title}): {problem}")
        found[same_title(reward.title)] = reward
    return list(found.values())


def same_title(title: str) -> str:
    """Equal for titles nobody could tell apart."""
    return " ".join(title.split()).casefold()


def missing_rewards(standard: Iterable[StandardReward], existing: Iterable[Reward], channel: Any) -> list[StandardReward]:
    """The standard rewards a town doesn't have yet and can use."""
    titles = {same_title(x.title) for x in existing}
    return [
        x for x in standard
        if same_title(x.title) not in titles and (not x.only_with or getattr(channel, x.only_with, False))
    ]
