"""Run with: python -m unittest tests.test_gifting

Gifts wait for the game to finish preparing a dungeon, since it doesn't answer
commands until then.
"""

import asyncio
from collections import deque
from contextlib import asynccontextmanager
import unittest
from types import SimpleNamespace
from unittest import mock

from bot import gameio, gifting
from bot.gameio import GameTimeoutError, RavenfallResponse
from bot.messagewaiter import BaseMessageWaiter
from bot.models import RFChannelSubEvent
from bot.helpers.registry import HelperCharacter
from tests.async_case import AsyncTestCase
from tests.fake_multichat import multichat_source


ITEM = SimpleNamespace(id="item-id", name="Rune Sword")


def make_town(sub_event=RFChannelSubEvent.NONE, source=None, hosted=False, say=None):
    manager = SimpleNamespace(helper_source=source or multichat_source())
    return SimpleNamespace(channel_id="gift-test", channel_name="town", sub_event=sub_event, manager=manager,
                           link=SimpleNamespace(hosted=hosted), send_chat_message=say or mock.AsyncMock())


def finish_preparing_after(town, sleeps: int):
    """An asyncio.sleep that ends the dungeon preparation after a number of sleeps."""
    calls = 0

    async def sleep(_seconds):
        nonlocal calls
        calls += 1
        if calls >= sleeps:
            town.sub_event = RFChannelSubEvent.DUNGEON_READY

    return sleep


class WaitWhileDungeonPreparesTests(AsyncTestCase):
    async def test_returns_straight_away_without_a_dungeon_being_prepared(self):
        on_wait = mock.AsyncMock()
        waited = await gameio.wait_while_dungeon_prepares(make_town(), on_wait)
        self.assertFalse(waited)
        on_wait.assert_not_awaited()

    async def test_waits_for_the_preparation_to_end(self):
        town = make_town(RFChannelSubEvent.DUNGEON_PREPARE)
        on_wait = mock.AsyncMock()
        with mock.patch("asyncio.sleep", finish_preparing_after(town, 3)):
            waited = await gameio.wait_while_dungeon_prepares(town, on_wait)
        self.assertTrue(waited)
        on_wait.assert_awaited_once()
        self.assertEqual(town.sub_event, RFChannelSubEvent.DUNGEON_READY)

    async def test_gives_up_after_the_maximum_wait(self):
        town = make_town(RFChannelSubEvent.DUNGEON_PREPARE)
        with self.assertRaises(GameTimeoutError):
            await gameio.wait_while_dungeon_prepares(town, max_wait=0)

    async def test_a_failing_notice_does_not_stop_the_gift(self):
        town = make_town(RFChannelSubEvent.DUNGEON_PREPARE)
        on_wait = mock.AsyncMock(side_effect=RuntimeError("chat is down"))
        with mock.patch("asyncio.sleep", finish_preparing_after(town, 1)):
            self.assertTrue(await gameio.wait_while_dungeon_prepares(town, on_wait))


class GetSenderStrTests(AsyncTestCase):
    async def test_safe_strips_elevated_roles_without_changing_default(self):
        raw_sender = {
            "Id": "user-id",
            "Username": "owner",
            "PlatformId": "42",
            "IsBroadcaster": True,
            "IsModerator": True,
            "IsSubscriber": True,
            "IsVip": True,
            "IsGameAdministrator": True,
            "IsGameModerator": True,
            "SubTier": 3,
        }

        @asynccontextmanager
        async def fake_session():
            yield object()

        with (
            mock.patch.object(gameio, "get_async_session", fake_session),
            mock.patch.object(gameio, "get_formatted_sender_data", mock.AsyncMock(return_value=raw_sender)),
        ):
            default_sender = await gameio.get_sender_str(make_town(), "owner")
            safe_sender = await gameio.get_sender_str(make_town(), "owner", safe=True)

        self.assertTrue(default_sender["IsBroadcaster"])
        self.assertTrue(default_sender["IsModerator"])
        self.assertTrue(default_sender["IsGameAdministrator"])
        self.assertTrue(default_sender["IsGameModerator"])

        self.assertFalse(safe_sender["IsBroadcaster"])
        self.assertFalse(safe_sender["IsModerator"])
        self.assertFalse(safe_sender["IsGameAdministrator"])
        self.assertFalse(safe_sender["IsGameModerator"])
        self.assertTrue(safe_sender["IsSubscriber"])
        self.assertTrue(safe_sender["IsVip"])
        self.assertEqual(safe_sender["Username"], "owner")
        self.assertEqual(safe_sender["PlatformId"], "42")
        self.assertEqual(safe_sender["SubTier"], 3)
        # Original dict is not mutated
        self.assertTrue(raw_sender["IsBroadcaster"])


class PlanGiftAllocationTests(unittest.TestCase):
    """plan_gift_allocation levels a target down across the best-stocked characters."""

    @staticmethod
    def plan(stocks, target, shuffle=None, **kwargs):
        """Plan over `(name, stock)` pairs, with shuffling pinned for determinism."""
        def no_shuffle(_candidates):
            return None

        with mock.patch.object(gifting.random, "shuffle", shuffle or no_shuffle):
            return gifting.plan_gift_allocation(list(stocks), target, **kwargs)

    def test_the_richest_candidate_is_picked_first(self):
        allocated = self.plan([("A", 100), ("B", 50), ("C", 10)], 30)
        self.assertEqual(allocated, [("A", 30)])

    def test_levels_down_two_givers_without_draining_one(self):
        allocated = self.plan([("A", 100), ("B", 80), ("C", 20)], 100)
        self.assertEqual(allocated, [("A", 60), ("B", 40)])

    def test_levels_down_three_givers_evenly(self):
        allocated = self.plan([("A", 100), ("B", 90), ("C", 80)], 100)
        self.assertEqual(allocated, [("A", 44), ("B", 33), ("C", 23)])
        self.assertEqual(sum(count for _, count in allocated), 100)

    def test_min_chunk_and_max_givers_limit_the_fan_out(self):
        stocks = [(f"char{index}", 50) for index in range(10)]
        allocated = self.plan(stocks, 15, min_chunk=5, max_givers=4)
        self.assertEqual(allocated, [("char0", 5), ("char1", 5), ("char2", 5)])

    def test_the_pool_expands_past_the_cap_to_cover_the_target(self):
        stocks = [(name, 2) for name in "ABCDE"]
        allocated = self.plan(stocks, 9, min_chunk=5, max_givers=2)
        self.assertEqual(allocated, [("A", 2), ("B", 2), ("C", 2), ("D", 2), ("E", 1)])

    def test_target_equal_to_total_stock_takes_everything(self):
        allocated = self.plan([("A", 10), ("B", 5)], 15)
        self.assertEqual(allocated, [("A", 10), ("B", 5)])

    def test_never_allocates_more_than_a_candidate_holds(self):
        allocated = self.plan([("A", 7), ("B", 3), ("C", 2)], 20)
        self.assertEqual(allocated, [("A", 7), ("B", 3), ("C", 2)])
        self.assertEqual(sum(count for _, count in allocated), 12)

    def test_zero_stock_candidates_are_ignored(self):
        allocated = self.plan([("A", 0), ("B", 5), ("C", 0)], 3)
        self.assertEqual(allocated, [("B", 3)])

    def test_nothing_is_planned_without_a_target_or_candidates(self):
        self.assertEqual(self.plan([], 5), [])
        self.assertEqual(self.plan([("A", 5)], 0), [])
        self.assertEqual(self.plan([("A", 5)], -3), [])

    def test_ties_rotate_with_the_shuffle(self):
        def reverse(candidates):
            candidates.reverse()

        allocated = self.plan([("A", 10), ("B", 10), ("C", 10)], 15, shuffle=reverse)
        self.assertEqual(allocated, [("C", 5), ("B", 5), ("A", 5)])


class SendItemsDuringDungeonPreparationTests(AsyncTestCase):
    async def test_items_are_gifted_once_the_dungeon_is_prepared(self):
        town = make_town(RFChannelSubEvent.DUNGEON_PREPARE, multichat_source(items=[
            {"user_name": "stock", "char_index": 0, "items": [
                {"id": "item-id", "amount": 5, "soulbound": False, "equipped": False},
            ]},
        ]))
        item = SimpleNamespace(id="item-id", name="Rune Sword")
        sent_during = []

        async def send_ravenfall(channel, message, timeout=15, forward=True):
            sent_during.append(channel.sub_event)
            return RavenfallResponse(response={"Args": [2]}, response_id="gift", formatted_response="")

        async def never_matches(*_args, **_kwargs):
            await asyncio.Event().wait()

        on_busy = mock.AsyncMock()
        with (
            mock.patch.object(gifting.ravenpy, "search_item", return_value=[(item, 100)]),
            mock.patch.object(gifting, "get_sender_str", mock.AsyncMock(return_value="sender")),
            mock.patch.object(gifting, "send_ravenfall", send_ravenfall),
            mock.patch.object(gifting, "wait_for_message", never_matches),
            mock.patch.object(gifting.RavenBotTemplates, "gift_item", return_value="gift"),
            mock.patch.object(gifting.RavenBotTemplates, "query_item_count", return_value="count"),
            mock.patch("asyncio.sleep", finish_preparing_after(town, 2)),
        ):
            await gifting.send_items("viewer", town, "rune sword", 2, on_busy=on_busy)

        on_busy.assert_awaited_once()
        self.assertTrue(sent_during)
        self.assertNotIn(RFChannelSubEvent.DUNGEON_PREPARE, sent_during)


class SendItemsAllocationTests(AsyncTestCase):
    """send_items balances item requests and re-plans when a gift falls short."""

    async def send(self, stocks, amount, replies=None, **town_options):
        """Run send_items with `(name, stock)` characters and scripted gift replies.

        A reply is a `(response_id, delivered)` pair or an exception to raise. Once
        the replies run out, each gift delivers its whole requested chunk.
        """
        source = multichat_source(items=[
            {
                "user_name": name,
                "char_index": index,
                "items": [{"id": ITEM.id, "amount": stock, "soulbound": False, "equipped": False}],
            }
            for index, (name, stock) in enumerate(stocks)
        ])
        town = make_town(source=source, **town_options)
        reply_queue = deque(replies or [])
        gifts = []
        tracked = source.client.track_item_use

        async def send_ravenfall(channel, message, timeout=15, forward=True):
            if message == "count":
                return RavenfallResponse(response={}, response_id=None, formatted_response="")
            _, requested = message
            reply = reply_queue.popleft() if reply_queue else None
            if isinstance(reply, Exception):
                raise reply
            if callable(reply):
                response_id, delivered = reply(requested)
            elif reply is None:
                response_id, delivered = "gift", requested
            else:
                response_id, delivered = reply
            return RavenfallResponse(response={"Args": [delivered]}, response_id=response_id, formatted_response="")

        def gift_item(sender, recipient_user_name, item_name, item_count):
            gifts.append((sender, item_count))
            return (sender, item_count)

        async def never_matches(*_args, **_kwargs):
            await asyncio.Event().wait()

        with (
            mock.patch.object(gifting.ravenpy, "search_item", return_value=[(ITEM, 100)]),
            mock.patch.object(gifting, "get_sender_str", mock.AsyncMock(side_effect=lambda _channel, name: name)),
            mock.patch.object(gifting, "send_ravenfall", send_ravenfall),
            mock.patch.object(gifting, "wait_for_message", never_matches),
            mock.patch.object(gifting.RavenBotTemplates, "gift_item", side_effect=gift_item),
            mock.patch.object(gifting.RavenBotTemplates, "query_item_count", return_value="count"),
            mock.patch.object(gifting.random, "shuffle", lambda _candidates: None),
        ):
            await gifting.send_items("viewer", town, ITEM.name, amount)
        return gifts, tracked

    async def test_a_request_is_balanced_across_stock_characters(self):
        gifts, tracked = await self.send([("A", 10), ("B", 10), ("C", 10)], 15)
        self.assertEqual(gifts, [("A", 5), ("B", 5), ("C", 5)])
        self.assertEqual([call.args[3] for call in tracked.await_args_list], [5, 5, 5])

    async def test_a_short_delivery_replans_the_untried_characters(self):
        gifts, tracked = await self.send(
            [("A", 10), ("B", 10), ("C", 10), ("D", 10)],
            20,
            replies=[("gift", 2)],
        )
        self.assertEqual(gifts, [("A", 5), ("B", 6), ("C", 6), ("D", 6)])
        self.assertEqual([call.args[3] for call in tracked.await_args_list], [2, 6, 6, 6])

    async def test_a_failed_gift_after_a_success_replans_the_rest(self):
        gifts, tracked = await self.send(
            [("A", 10), ("B", 10), ("C", 10), ("D", 10)],
            20,
            replies=[("gift", 5), ("gift_item_not_owned", 0)],
        )
        self.assertEqual(gifts, [("A", 5), ("B", 5), ("C", 8), ("D", 7)])
        self.assertEqual([call.args[3] for call in tracked.await_args_list], [5, 8, 7])

    async def test_an_exception_after_a_success_replans_the_rest(self):
        gifts, __ = await self.send(
            [("A", 10), ("B", 10), ("C", 10), ("D", 10)],
            20,
            replies=[("gift", 5), GameTimeoutError("no reply")],
        )
        self.assertEqual(gifts, [("A", 5), ("B", 5), ("C", 8), ("D", 7)])

    async def test_the_hosted_ravenbots_town_hears_who_gifted_what(self):
        say = mock.AsyncMock()
        stocks, replies = [("A", 10), ("B", 10), ("C", 10)], [("gift", 5), ("gift_item_not_owned", 0)]
        await self.send(stocks, 15, replies, say=say)
        say.assert_not_awaited()  # RavenBot posts the game's answers there
        await self.send(stocks, 15, replies, hosted=True, say=say)
        self.assertEqual([c.args[0] for c in say.await_args_list], [
            f"A gifted 5× {ITEM.name} to viewer.", f"C gifted 10× {ITEM.name} to viewer.",
        ])

    async def test_a_line_that_cannot_be_said_changes_nothing(self):
        say = mock.AsyncMock(side_effect=RuntimeError("no chat"))
        with self.assertLogs(gifting.logger, "WARNING"):
            gifts, __ = await self.send([("A", 10), ("B", 10)], 10, hosted=True, say=say)
        self.assertEqual(gifts, [("A", 5), ("B", 5)])

    async def test_at_most_four_characters_give_when_they_can_cover_the_request(self):
        gifts, __ = await self.send([(f"char{index}", 50) for index in range(10)], 40)
        self.assertEqual(gifts, [("char0", 10), ("char1", 10), ("char2", 10), ("char3", 10)])

    async def test_sending_all_stock_expands_across_every_character(self):
        gifts, __ = await self.send([("A", 7), ("B", 3)], -1)
        self.assertEqual(gifts, [("A", 7), ("B", 3)])


class GiftOnceUnrelatedMessageTests(AsyncTestCase):
    """Other game messages arrive while a gift waits for its reply."""

    async def gift_during(self, message):
        town = make_town()
        town.ravenfall_waiter = BaseMessageWaiter()
        town.rfloc = mock.Mock()
        town.rfloc.identify_string.return_value = SimpleNamespace(key="gift_item_not_owned")
        town.rfloc.translate_string.return_value = ""

        async def send_ravenfall(channel, _message, timeout=15, forward=True):
            await channel.ravenfall_waiter.process_message(message)
            await asyncio.sleep(0.05)
            return RavenfallResponse(response={"Args": [20]}, response_id="gift", formatted_response="")

        with (
            mock.patch.object(gifting, "get_sender_str", mock.AsyncMock(return_value="sender")),
            mock.patch.object(gifting, "send_ravenfall", send_ravenfall),
            mock.patch.object(gifting.RavenBotTemplates, "gift_item", return_value="gift"),
        ):
            giver = HelperCharacter(char_id="c", twitch_id="1", login="stock", index=1)
            return await gifting.gift_once(town, giver, "viewer", ITEM, 20)

    async def test_a_message_without_args_does_not_fail_the_gift(self):
        delivered = await self.gift_during({"Format": "Paprika was found by someone.", "Args": []})
        self.assertEqual(delivered, 20)

    async def test_a_not_owned_message_still_ends_the_gift(self):
        delivered = await self.gift_during(
            {"Format": "You do not have any {itemName} to gift.", "Args": [ITEM.name]}
        )
        self.assertEqual(delivered, 0)


class SendCoinsTests(AsyncTestCase):
    """send_coins balances coin requests across stock characters, one gift each."""

    async def send(self, replies, amount, coins=(10, 10, 10), **town_options):
        """Run send_coins with `coins` per stock character and scripted replies.

        A reply is a `(response_id, delivered)` pair, a callable taking the
        requested amount, or an exception to raise. Once the replies run out, each
        gift delivers its whole requested chunk.
        """
        town = make_town(source=multichat_source(
            coins=[{"user_name": f"stock{i}", "coins": c} for i, c in enumerate(coins)],
        ), **town_options)
        reply_queue = deque(replies)
        gifts = []

        async def send_ravenfall(channel, message, timeout=15, forward=True):
            if message == "warmup":
                return RavenfallResponse(response={}, response_id=None, formatted_response="")
            _, requested = message
            reply = reply_queue.popleft() if reply_queue else None
            if isinstance(reply, Exception):
                raise reply
            if callable(reply):
                response_id, delivered = reply(requested)
            elif reply is None:
                response_id, delivered = "gift_coins", requested
            else:
                response_id, delivered = reply
            return RavenfallResponse(response={"Args": ["viewer", delivered]}, response_id=response_id, formatted_response="")

        def gift_item(sender, recipient_user_name, item_name, item_count):
            gifts.append((sender, item_count))
            return (sender, item_count)

        with (
            mock.patch.object(gifting.random, "shuffle", lambda _candidates: None),
            mock.patch.object(gifting, "get_sender_str", mock.AsyncMock(side_effect=lambda _ch, name: name)),
            mock.patch.object(gifting, "send_ravenfall", send_ravenfall),
            mock.patch.object(gifting.RavenBotTemplates, "query_resources", return_value="warmup"),
            mock.patch.object(gifting.RavenBotTemplates, "gift_item", side_effect=gift_item),
        ):
            await gifting.send_coins("viewer", town, amount)
        return gifts

    async def test_a_failed_gift_after_a_success_replans_the_rest(self):
        gifts = await self.send(
            [("gift_coins", 5), ("something_else", 0)],
            amount=15,
        )
        self.assertEqual(gifts, [("stock0", 8), ("stock1", 10), ("stock2", 10)])

    async def test_the_hosted_ravenbots_town_hears_who_gifted_what(self):
        say = mock.AsyncMock()
        await self.send([], amount=3001, coins=(5000, 1), hosted=True, say=say)
        self.assertEqual([c.args[0] for c in say.await_args_list], ["stock0 gifted 3,001 coins to viewer."])

    async def test_running_out_reports_what_was_sent(self):
        with self.assertRaises(gifting.PartialSendError) as caught:
            await self.send([None, None, ("something_else", 0)], amount=27)
        self.assertEqual(caught.exception.items_sent, 18)

    async def test_recipient_leaving_reports_what_was_sent(self):
        with self.assertRaises(gifting.RecipientNotFoundError) as caught:
            await self.send([None, ("gift_player_not_found", 0)], amount=20)
        self.assertEqual(caught.exception.items_sent, 10)

    async def test_coins_are_balanced_across_the_richest_characters(self):
        gifts = await self.send([], amount=10000, coins=(5000, 5000, 5000))
        self.assertEqual(gifts, [("stock0", 3334), ("stock1", 3333), ("stock2", 3333)])

    async def test_a_short_delivery_replans_the_rest(self):
        gifts = await self.send(
            [("gift_coins", 1000)],
            amount=10000,
            coins=(3000, 3000, 3000, 3000),
        )
        self.assertEqual(gifts, [("stock0", 2500), ("stock1", 3000), ("stock2", 3000), ("stock3", 3000)])

    async def test_coins_are_spread_over_several_characters_with_a_minimum_chunk(self):
        gifts = await self.send([], amount=3000, coins=(5000,) * 10)
        self.assertEqual(gifts, [("stock0", 1000), ("stock1", 1000), ("stock2", 1000)])

    async def test_sending_all_coins_expands_across_every_character(self):
        gifts = await self.send([], amount=-1, coins=(3000, 3000, 3000))
        self.assertEqual(gifts, [("stock0", 3000), ("stock1", 3000), ("stock2", 3000)])


class GiftLockTests(unittest.TestCase):
    def test_same_lock_per_town_and_distinct_across_towns(self):
        town_a = SimpleNamespace(channel_id="lock-test-a")
        town_b = SimpleNamespace(channel_id="lock-test-b")
        try:
            lock_a1 = gifting.gift_lock(town_a)
            lock_a2 = gifting.gift_lock(town_a)
            lock_b = gifting.gift_lock(town_b)
            self.assertIs(lock_a1, lock_a2)
            self.assertIsNot(lock_a1, lock_b)
            self.assertIsInstance(lock_a1, asyncio.Lock)
        finally:
            gifting.channel_item_gift_locks.pop("lock-test-a", None)
            gifting.channel_item_gift_locks.pop("lock-test-b", None)


if __name__ == "__main__":
    unittest.main()
