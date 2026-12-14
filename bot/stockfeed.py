"""Each town's stock for the site's item reference (`/items`), while someone has it open.

The site demands the `stock` topic's `all` key while any viewer has `/items`
open (`web/items.py`). While it does, `StockFeed` reads every town's stock
characters' items and coins from ravenfall-multichat (`get_char_items`,
`get_char_coins`, the counts `!stock` uses; never a game query) every
`interval` seconds, and publishes each town's counts on the `stock` topic, key
the town:

    {"town": "borkedcube", "items": {"Abraxas Bar": 27, ...}, "coins": 1234567, "at": <unix time>}

Equipped items aren't counted (they can't be sent). A town whose read fails
keeps its last payload; `coins` is null when only the coins failed. Polling
stops `grace` seconds after the last viewer leaves.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

from ravenpy import ravenpy

from . import sitepush
from .multichat_command import get_char_coins, get_char_items

if TYPE_CHECKING:
    from .ravenfallchannel import RFChannel
    from .ravenfallmanager import RFChannelManager

logger = logging.getLogger(__name__)

TOPIC = "stock"
DEMAND_KEY = "all"
INTERVAL_S = 45.0
GRACE_S = 60.0
TICK_S = 1.0
POLL_TIMEOUT_S = 20.0


def stock_counts(users: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Item name -> how many the stock characters have, equipped items left out.

    Args:
        users: `get_char_items`'s `data`: each character's `items`, with `id`,
            `amount` and `equipped`.
    """
    counts: dict[str, int] = {}
    for user in users:
        for user_item in user.get("items") or ():
            if user_item.get("equipped"):
                continue
            item = ravenpy._items_id_data.get(user_item.get("id"))
            amount = user_item.get("amount") or 0
            if item is None or amount <= 0:
                continue
            counts[item.name] = counts.get(item.name, 0) + int(amount)
    return counts


def coin_total(users: Iterable[Mapping[str, Any]]) -> int:
    """The coins the stock characters have (`get_char_coins`'s `data`)."""
    return sum(max(0, int(u.get("coins") or 0)) for u in users)


async def fetch_stock(channel: RFChannel) -> dict[str, Any] | None:
    """A town's stock payload, or None when its items can't be read."""
    items, coins = await asyncio.gather(get_char_items(channel.channel_id), get_char_coins(channel.channel_id))
    if items.get("status") != 200 or not isinstance(items.get("data"), list):
        logger.info("Couldn't read %s's stock for the site: %s", channel.channel_name, items.get("error"))
        return None
    total = coin_total(coins["data"]) if coins.get("status") == 200 and isinstance(coins.get("data"), list) else None
    return {"town": channel.channel_name.lower(), "items": stock_counts(items["data"]), "coins": total,
            "at": time.time()}


class StockFeed:
    """Publishes every town's stock while the site's `/items` has a viewer.

    Args:
        manager: The towns.
        publish: `sitepush.publish` (tests replace it).
        demand: The `stock` keys the site wants now.
        enabled: Whether the site is on.
        fetch: A town's payload, or None (`fetch_stock`).
        subscribe_demand: `sitepush.add_demand_listener`; demand turning on polls at once.
    """

    def __init__(
        self,
        manager: RFChannelManager,
        *,
        publish: Callable[[str, str, Any], bool] | None = None,
        demand: Callable[[], Iterable[str]] | None = None,
        enabled: Callable[[], bool] | None = None,
        fetch: Callable[[RFChannel], Any] | None = None,
        subscribe_demand: Callable[[sitepush.DemandListener], Callable[[], None]] | None = None,
        interval: float = INTERVAL_S,
        grace: float = GRACE_S,
        tick: float = TICK_S,
        poll_timeout: float = POLL_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.manager = manager
        self._publish = publish or sitepush.publish
        self._demand = demand or (lambda: sitepush.demand(TOPIC))
        self._enabled = enabled or sitepush.enabled
        self._fetch = fetch or fetch_stock
        self._subscribe_demand = subscribe_demand or sitepush.add_demand_listener
        self.interval = interval
        self.grace = grace
        self.tick_s = tick
        self.poll_timeout = poll_timeout
        self.clock = clock
        self._last_demanded: float | None = None
        self._next_due = 0.0
        self._poll: asyncio.Task[None] | None = None
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self.polls = 0

    def towns(self) -> dict[str, RFChannel]:
        return {c.channel_name.lower(): c for c in self.manager.channels}

    @property
    def watched(self) -> bool:
        return self._last_demanded is not None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._loop = asyncio.get_running_loop()
            if self._unsubscribe is None:
                self._unsubscribe = self._subscribe_demand(self._on_demand)
            self._task = asyncio.create_task(self._run(), name="stock-feed")

    async def stop(self) -> None:
        unsubscribe, self._unsubscribe = self._unsubscribe, None
        if unsubscribe is not None:
            unsubscribe()
        tasks = [t for t in (self._task, self._poll) if t is not None]
        self._task = self._poll = None
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _on_demand(self, topic: str, _keys: frozenset[str]) -> None:
        loop = self._loop
        if topic != TOPIC or self._task is None or loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._safe_tick)
        except RuntimeError:
            pass

    def _safe_tick(self) -> None:
        try:
            self.tick()
        except Exception:
            logger.exception("Stock feed tick failed")

    async def _run(self) -> None:
        while True:
            self._safe_tick()
            await asyncio.sleep(self.tick_s)

    def tick(self) -> None:
        """Starts a poll of every town when one is due."""
        if not self._enabled():
            self._last_demanded = None
            return
        now = self.clock()
        if DEMAND_KEY in set(self._demand()):
            if self._last_demanded is None:
                self._next_due = now  # Someone just opened the page: read now.
            self._last_demanded = now
        if self._last_demanded is None:
            return
        if now - self._last_demanded > self.grace:
            self._last_demanded = None
            return
        if self._poll is not None and not self._poll.done():
            return
        if now >= self._next_due:
            self._next_due = now + self.interval
            self._poll = asyncio.create_task(self.poll(), name="stock-feed-poll")

    async def poll(self) -> None:
        """Reads every town's stock and publishes the ones that answered."""
        self.polls += 1
        towns = self.towns()

        async def one(key: str, channel: RFChannel) -> None:
            try:
                payload = await asyncio.wait_for(self._fetch(channel), self.poll_timeout)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Couldn't read %s's stock for the site", key, exc_info=True)
                return
            if payload is not None:
                self._publish(TOPIC, key, payload)

        await asyncio.gather(*(one(k, c) for k, c in towns.items()))
