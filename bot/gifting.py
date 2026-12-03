"""Stock queries, inventory checks, and gifting helpers for Ravenfall towns.

Gathers stock across the town's characters, serialises gifts per town, verifies
unanswered gifts against the recipient's inventory, and tracks stock usage.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections import deque
from collections.abc import Sequence
from typing import TYPE_CHECKING, Dict, Tuple

from ravenpy import ravenpy
from ravenpy.ravenpy import Item

from bot.gameio import (
    CouldNotSendItemsError,
    CouldNotSendMessageError,
    GameTimeoutError,
    ItemNotFoundError,
    OutOfItemsError,
    PartialSendError,
    RecipientNotFoundError,
    UnconfirmedSendError,
    get_sender_str,
    send_ravenfall,
    wait_for_message,
    wait_while_dungeon_prepares,
)
from bot.message_templates import RavenBotTemplates
from bot.messageprocessor import RavenfallMessage
from bot.models import RFChannelSubEvent
from bot.multichat_command import get_char_coins, get_char_items, track_coin_use, track_item_use

if TYPE_CHECKING:
    from bot.ravenfallchannel import RFChannel


logger = logging.getLogger(__name__)

# Seconds between the checks of a recipient's inventory after a gift got no reply
VERIFY_RETRY_DELAY = 3
VERIFY_ATTEMPTS = 3

ITEM_NOT_OWNED_IDS = ("item_not_owned", "set_pet_not_owned")
ITEM_NOT_IN_INVENTORY_IDS = ("item_not_found", "item_not_found_suggest")

# Fan-out guards: a request is split across at most a few givers, with a chunk
# big enough to be worth a gift, so a town doesn't send dozens of single units.
DEFAULT_MAX_GIVERS = 4
ITEM_MIN_CHUNK = 5
COIN_MIN_CHUNK = 1000

channel_item_gift_locks: Dict[str, asyncio.Lock] = {}


def gift_lock(channel: RFChannel) -> asyncio.Lock:
    """Return the per-town lock serialising stock gifts for `channel`."""
    lock = channel_item_gift_locks.get(channel.channel_id)
    if lock is None:
        lock = asyncio.Lock()
        channel_item_gift_locks[channel.channel_id] = lock
    return lock


async def get_coins_count(channel: RFChannel):
    """Return total coins available across characters in `channel`."""
    char_coins = await get_char_coins(channel.channel_id)
    total_coins = 0
    for user in char_coins["data"]:
        if user["coins"] <= 0:
            continue
        total_coins += user["coins"]
    return total_coins


def get_item(item_name: str) -> Item:
    """Return a Ravenfall Item matching `item_name` or None if not found/confident."""
    item_search_results = ravenpy.search_item(item_name, limit=1)
    if not item_search_results:
        return None
    if item_search_results[0][1] < 85:
        return None
    return item_search_results[0][0]


async def get_item_count(channel: RFChannel, item_name: str) -> Tuple[Item, int]:
    """Return (Item, total_count) of non-equipped items available in `channel`."""
    item = get_item(item_name)
    if item is None:
        return None, 0
    char_items = await get_char_items(channel.channel_id)
    total_items = 0
    for user in char_items["data"]:
        for user_item in user["items"]:
            if user_item['equipped']:
                continue
            if user_item["id"] == item.id:
                total_items += user_item["amount"]
                break
    return item, total_items


async def get_all_item_count(channel: RFChannel) -> Dict[str, int]:
    """Return mapping of item name to total count available in `channel`."""
    char_items = await get_char_items(channel.channel_id)
    total_items = {}
    for user in char_items["data"]:
        for user_item in user["items"]:
            if user_item['equipped']:
                continue
            item = ravenpy._items_id_data.get(user_item["id"])
            if item is None:
                continue
            if item.name in total_items:
                total_items[item.name] += user_item["amount"]
            else:
                total_items[item.name] = user_item["amount"]
    return total_items


async def query_player_item_count(channel: RFChannel, user_name: str, item: Item, timeout: int = 10, log=None) -> int | None:
    """Ask the game how many of `item` a player has, as that player, without posting the reply in chat.

    Returns None if the game gave no usable answer.

    Raises:
        RecipientNotFoundError: If the player is not in the game, or the bot has never
            seen them in this town and so can't speak for them.
    """
    log = log or logger
    sender = await get_sender_str(channel, user_name)
    # RavenBot leaves Id empty for almost everyone, and the game then finds the
    # player by Platform and PlatformId, so only that has to be known
    if not sender.get("PlatformId"):
        raise RecipientNotFoundError(f"No sender data for {user_name} in {channel.channel_name}")
    try:
        response = await send_ravenfall(
            channel,
            RavenBotTemplates.query_item_count(sender=sender, item_name=item.name),
            timeout=timeout,
            forward=False,
        )
    except (GameTimeoutError, CouldNotSendMessageError) as e:
        log.info(f"!count {item.name} as {user_name}: no answer ({e})")
        return None
    args = response.response.get("Args") or []
    log.debug(
        f"!count {item.name} as {user_name}: {response.response_id} "
        f"format={response.response.get('Format')!r} args={args!r}"
    )
    if response.response_id == "item_count":
        try:
            if len(args) > 1 and str(args[1]).lower() != item.name.lower():
                log.warning(f"!count {item.name} as {user_name} answered for {args[1]}")
                return None
            return int(args[0])
        except (ValueError, TypeError, IndexError):
            return None
    if response.response_id in ITEM_NOT_OWNED_IDS:
        return 0
    if response.response_id in ITEM_NOT_IN_INVENTORY_IDS:
        # !count only searches the player's own items, so an item they don't have
        # comes back as not found, often with suggestions from their inventory.
        # It's only a 0 if it's about the exact name asked for.
        if args and str(args[0]).strip().lower() == item.name.lower():
            return 0
        log.warning(f"!count {item.name} as {user_name}: not found for query {args[:1]!r}")
        return None
    if response.response_id == "not_playing":
        raise RecipientNotFoundError(f"{user_name} is not in the game")
    return None


async def verify_gift(channel: RFChannel, user_name: str, item: Item, baseline: int | None, sent: int, log=None) -> int | None:
    """After a gift got no reply, work out how many of it arrived from the recipient's count.

    Returns the number delivered (0 to `sent`), or None if it couldn't be found out.

    Raises:
        RecipientNotFoundError: If the recipient has left.
    """
    log = log or logger
    if baseline is None:
        log.warning(f"Can't check the gift of {sent}x {item.name} to {user_name}: no count from before it")
        return None
    attempts = 0
    while attempts < VERIFY_ATTEMPTS:
        # The game doesn't answer while it prepares a dungeon, so that time doesn't use up a try
        await wait_while_dungeon_prepares(channel)
        await asyncio.sleep(VERIFY_RETRY_DELAY)
        if channel.sub_event == RFChannelSubEvent.DUNGEON_PREPARE:
            continue
        attempts += 1
        count = await query_player_item_count(channel, user_name, item, log=log)
        if count is None:
            log.info(f"Check {attempts}/{VERIFY_ATTEMPTS} of the gift of {sent}x {item.name} to {user_name}: no answer")
            continue
        delivered = max(0, min(sent, count - baseline))
        log.info(
            f"Check of the gift of {sent}x {item.name} to {user_name}: {baseline} before, {count} now, "
            f"counted as {delivered} delivered" + (" (capped)" if delivered != count - baseline else "")
        )
        return delivered
    return None


def plan_gift_allocation[T](
    candidates: Sequence[tuple[T, int]],
    target: int,
    *,
    min_chunk: int = 1,
    max_givers: int | None = None,
) -> list[tuple[T, int]]:
    """Split `target` across the best-stocked candidates, levelling them down together.

    Candidates are shuffled, then stably sorted by stock descending: the richest
    characters are always picked first, while tied characters rotate from request
    to request. The working pool is capped so a request doesn't fan out into many
    tiny gifts, then expanded minimally when the capped pool can't cover `target`.

    Allocation is reverse water-filling: a horizontal line is lowered from the
    highest stock until `min(target, pool stock)` units are used up, so givers
    lose stock together instead of one account being drained first.

    Args:
        candidates: `(candidate, stock)` pairs. Entries with `stock <= 0` are ignored.
        target: Total units to allocate.
        min_chunk: Smallest chunk worth a separate gift. Caps the pool at
            `target // min_chunk` givers, but never below one.
        max_givers: Optional hard cap on the number of givers. The pool is still
            expanded past it when needed to reach `target`.

    Returns:
        `(candidate, allocated)` pairs with `allocated > 0`, in working-pool order
        (stock descending). Empty if `target <= 0` or there is no stock.
    """
    if target <= 0:
        return []

    pool = [(candidate, stock) for candidate, stock in candidates if stock > 0]
    if not pool:
        return []
    random.shuffle(pool)
    pool.sort(key=lambda entry: entry[1], reverse=True)

    chunk_cap = max(1, target // max(1, min_chunk))
    cap = min(len(pool), chunk_cap)
    if max_givers is not None:
        cap = min(cap, max(1, max_givers))
    pool_stock = sum(stock for _, stock in pool[:cap])
    while pool_stock < target and cap < len(pool):
        pool_stock += pool[cap][1]
        cap += 1

    working = pool[:cap]
    stocks = [stock for _, stock in working]
    allocations = [0] * len(working)
    remaining = min(target, pool_stock)
    level = stocks[0]
    k = 1
    while remaining > 0:
        next_level = stocks[k] if k < len(stocks) else 0
        delta = level - next_level
        band = delta * k
        if remaining >= band:
            for index in range(k):
                allocations[index] += delta
            remaining -= band
            level = next_level
            k += 1
        else:
            share, extra = divmod(remaining, k)
            for index in range(k):
                allocations[index] += share + (1 if index < extra else 0)
            remaining = 0

    return [
        (candidate, allocated)
        for (candidate, _), allocated in zip(working, allocations)
        if allocated > 0
    ]


async def send_coins(target_user_name: str, channel: RFChannel, amount: int, on_busy=None):
    """Send coins to `target_user_name` by aggregating coins from other characters.

    Coins are gathered in balanced chunks from the richest characters first.
    Waits out dungeon preparation before each gift, awaiting `on_busy` the first
    time. A gift that delivers less than planned clears the rest of the plan, so
    the shortfall is spread across the remaining characters.

    Raises:
        OutOfItemsError: If there are not enough coins.
        RecipientNotFoundError: If recipient is not found in-game.
    """
    async with gift_lock(channel):
        char_coins = await get_char_coins(channel.channel_id)
        total_coins = 0
        for user in char_coins["data"]:
            if user["coins"] <= 0:
                continue
            if user["user_name"].lower() == target_user_name.lower():
                continue
            total_coins += user["coins"]

        if total_coins < amount:
            raise OutOfItemsError("Not enough stock")

        if amount != -1:
            coins_remaining = amount
        else:
            coins_remaining = total_coins
        to_send_total = coins_remaining
        remaining_pool = [
            user for user in char_coins["data"]
            if user["coins"] > 0 and user["user_name"].lower() != target_user_name.lower()
        ]
        plan: deque[tuple[dict, int]] = deque()
        one_coin_successful = False
        while coins_remaining > 0 and remaining_pool:
            if not plan:
                plan.extend(plan_gift_allocation(
                    [(user, user["coins"]) for user in remaining_pool],
                    coins_remaining,
                    min_chunk=COIN_MIN_CHUNK,
                    max_givers=DEFAULT_MAX_GIVERS,
                ))
                if not plan:
                    break

            giver, coins_to_send = plan.popleft()
            remaining_pool = [user for user in remaining_pool if user is not giver]

            logger.info(f"Sending {coins_to_send} coins to {target_user_name} from {giver['user_name']}")

            if await wait_while_dungeon_prepares(channel, on_busy):
                on_busy = None

            if not one_coin_successful:
                try:
                    await send_ravenfall(
                        channel, RavenBotTemplates.query_resources(
                            sender = await get_sender_str(channel, giver["user_name"]),
                        ),
                        timeout=2
                    )
                except Exception as e:
                    logger.info(f"Warmup failed: {e}")

            send_exception = None
            delivered = 0
            try:
                response = await send_ravenfall(
                    channel, RavenBotTemplates.gift_item(
                        sender = await get_sender_str(channel, giver["user_name"]),
                        recipient_user_name = target_user_name,
                        item_name = "coins",
                        item_count = coins_to_send,
                    )
                )
            except Exception as e:
                logger.error(f"Failed to send coins to {target_user_name} from {giver['user_name']}: {e!r}", exc_info=True)
                response = None
                send_exception = e

            if send_exception is not None:
                if not one_coin_successful:
                    raise send_exception
                # Nothing was sent from this character: re-plan the rest
            elif response.response_id not in ("gift_coins", "gift_coins_one"):
                logger.info(f"Failed to send coins to {target_user_name} from {giver['user_name']}: {response.response_id}")
                if response.response_id in ("gift_player_not_found", "send_player_not_found", "gift_fail_target_missing"):
                    raise RecipientNotFoundError("Recipient is not in the game", to_send_total - coins_remaining)
                if not one_coin_successful:
                    raise CouldNotSendItemsError("Failed to send coins")
                # Nothing was sent from this character: re-plan the rest
            else:
                if response.response_id == "gift_coins_one":
                    delivered = 1
                else:
                    delivered = int(response.response["Args"][1])
                if delivered > 0:
                    try:
                        await track_coin_use(giver["user_name"], delivered)
                    except Exception:
                        logger.warning(f"Could not track coin use: {giver['user_name']} {delivered}x coin")

            coins_remaining -= delivered
            if delivered < coins_to_send:
                plan.clear()
            one_coin_successful = True

        if amount != -1 and coins_remaining > 0:
            raise PartialSendError(f"Ran out of coins ({coins_remaining} remaining)", amount - coins_remaining)


async def gift_once(
    channel: RFChannel,
    giver_name: str,
    char_index: int,
    recipient_name: str,
    item: Item,
    count: int,
    *,
    warmup: bool = False,
    verify_recipient: bool = False,
    sent_so_far: int = 0,
    raise_on_failure: bool = True,
    log=None,
) -> int:
    """Gift one chunk of `count` of `item` from `giver_name` to `recipient_name`.

    Returns how many arrived, tracking stock usage when any were delivered.
    """
    log = log or logger
    baseline = None
    if verify_recipient:
        # RecipientNotFoundError goes to the caller: nothing has been sent in this chunk
        baseline = await query_player_item_count(channel, recipient_name, item, log=log)
        log.info(f"{recipient_name} has {baseline if baseline is not None else '?'}x {item.name} before the gift")

    send_exception = None
    def no_recipient_check(msg: RavenfallMessage):
        bad_messages = (
            "You do not have any {itemName} to gift.",
            "Could not find an item or player matching the query '{query}'"
        )
        bad_args = (
            item.name,
            f"{recipient_name} {item.name} {count}"
        )
        format_match = msg['Format'] in bad_messages
        username_match = msg["Args"][0] in bad_args
        return format_match and username_match

    if warmup:
        try:
            await send_ravenfall(
                channel, RavenBotTemplates.query_item_count(
                    sender = await get_sender_str(channel, giver_name),
                    item_name=item.name
                ),
                timeout=2,
                forward=not verify_recipient,
            )
        except Exception as e:
            log.info(f"Warmup failed: {e}")

    task1 = asyncio.create_task(wait_for_message(channel, no_recipient_check, timeout=15))
    task2 = asyncio.create_task(send_ravenfall(
        channel, RavenBotTemplates.gift_item(
            sender = await get_sender_str(channel, giver_name),
            recipient_user_name = recipient_name,
            item_name = item.name,
            item_count = count,
        )
    ))
    done, pending = await asyncio.wait(
        [task1, task2],
        return_when=asyncio.FIRST_COMPLETED,
        timeout=15
    )
    try:
        if not done:
            raise GameTimeoutError("Timed out waiting for response")
        response = done.pop().result()
    except Exception as e:
        log.info(f"Failed to send {item.name} to {recipient_name} from {giver_name}: {e!r}", exc_info=True)
        response = None
        send_exception = e
    for p in pending:
        p.cancel()

    if send_exception is not None and verify_recipient:
        # The gift may have gone through without a reply: count what the recipient has now
        try:
            delivered = await verify_gift(channel, recipient_name, item, baseline, count, log=log)
        except RecipientNotFoundError:
            log.warning(f"{recipient_name} left before the gift of {count}x {item.name} could be checked")
            raise UnconfirmedSendError(
                "Recipient left before the gift could be checked", sent_so_far,
                unconfirmed=count, baseline=baseline, recipient_absent=True,
            )
        except Exception as e:
            log.warning(f"Checking the gift of {count}x {item.name} failed: {e!r}", exc_info=True)
            delivered = None
        if delivered is None:
            log.error(f"Could not confirm the gift of {count}x {item.name} to {recipient_name}")
            raise UnconfirmedSendError(
                "Could not confirm the gift", sent_so_far,
                unconfirmed=count, baseline=baseline,
            )
        if delivered > 0:
            try:
                await track_item_use(giver_name, char_index, item.id, delivered)
            except Exception:
                log.warning(f"Could not track item use: {giver_name}:{char_index} - {delivered}x {item.name}")
        return delivered

    if send_exception is not None:
        if raise_on_failure:
            raise send_exception
        return 0

    log.debug(
        f"Gift reply: {response.response_id} format={response.response.get('Format')!r} "
        f"args={response.response.get('Args')!r}"
    )
    if response.response_id not in ("gift", "gift_item_not_owned"):
        log.info(f"Failed to send {item.name} to {recipient_name} from {giver_name}: {response.response_id}")
        if response.response_id in ("gift_player_not_found", "send_player_not_found", "gift_fail_target_missing"):
            raise RecipientNotFoundError("Recipient is not in the game", sent_so_far)
        if raise_on_failure:
            raise CouldNotSendItemsError("Failed to send items")

    items_sent = 0
    if response is not None:
        if response.response_id == "gift_item_not_owned":
            items_sent = 0
        elif response.response_id == "gift":
            items_sent = int(response.response["Args"][0])
        else:
            items_sent = 0
    if items_sent > 0:
        try:
            await track_item_use(giver_name, char_index, item.id, items_sent)
        except Exception as e:
            log.warning(f"Could not track item use: {giver_name}:{char_index} - {items_sent}x {item.name}")
    return items_sent


async def send_items(target_user_name: str, channel: RFChannel, item_name: str, amount: int, on_busy=None,
                     verify_recipient: bool = False, log=None):
    """Send `amount` of `item_name` to `target_user_name` from available stock in `channel`.

    Waits out dungeon preparation before each gift, awaiting `on_busy` the first time.
    Items are gathered in balanced chunks from the richest characters first. A gift
    that delivers fewer than planned clears the rest of the plan, so the shortfall is
    spread across the remaining characters.

    With `verify_recipient`, the recipient's count of the item is taken before each
    gift, and a gift that gets no reply is settled by counting again instead of being
    treated as failed. `log` is the logger to write to (e.g. an exchange session's).

    Raises:
        ItemNotFoundError, OutOfItemsError, RecipientNotFoundError, PartialSendError,
        UnconfirmedSendError (only with verify_recipient)
    """
    log = log or logger
    async with gift_lock(channel):
        item_search_results = ravenpy.search_item(item_name, limit=1)
        if not item_search_results:
            raise ItemNotFoundError("Item not found")
        if item_search_results[0][1] < 85:
            raise ItemNotFoundError("Item not found")
        item = item_search_results[0][0]

        char_items = await get_char_items(channel.channel_id)
        total_items = 0
        user_items = []
        for user in char_items["data"]:
            if user["user_name"].lower() == target_user_name.lower():
                continue
            for user_item in user["items"]:
                if user_item['soulbound'] or user_item['equipped']:
                    continue
                if user_item["id"] == item.id:
                    total_items += user_item["amount"]
                    user_items.append({
                        "user_name": user["user_name"],
                        "char_index": user["char_index"],
                        "amount": user_item["amount"],
                    })
                    break

        if total_items < amount:
            raise OutOfItemsError("Not enough stock")

        if amount != -1:
            items_remaining = amount
        else:
            items_remaining = total_items
        to_send_total = items_remaining
        plan: deque[tuple[dict, int]] = deque()
        one_item_successful = False
        while items_remaining > 0 and user_items:
            if not plan:
                plan.extend(plan_gift_allocation(
                    [(user_item, user_item["amount"]) for user_item in user_items],
                    items_remaining,
                    min_chunk=ITEM_MIN_CHUNK,
                    max_givers=DEFAULT_MAX_GIVERS,
                ))
                if not plan:
                    break

            user_item, items_to_send = plan.popleft()
            user_items = [candidate for candidate in user_items if candidate is not user_item]

            log.info(f"Sending {items_to_send}x {item.name} to {target_user_name} from {user_item['user_name']}")

            if await wait_while_dungeon_prepares(channel, on_busy):
                on_busy = None

            delivered = await gift_once(
                channel,
                user_item["user_name"],
                user_item["char_index"],
                target_user_name,
                item,
                items_to_send,
                warmup=not one_item_successful,
                verify_recipient=verify_recipient,
                sent_so_far=to_send_total - items_remaining,
                raise_on_failure=not one_item_successful,
                log=log,
            )
            items_remaining -= delivered
            if delivered < items_to_send:
                plan.clear()
            one_item_successful = True

        if amount != -1 and items_remaining > 0:
            raise PartialSendError(f"Ran out of items ({items_remaining} remaining)", amount - items_remaining)
