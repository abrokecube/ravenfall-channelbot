"""Run with: python -m unittest tests.test_gifting

Gifts wait for the game to finish preparing a dungeon, since it doesn't answer
commands until then.
"""

import asyncio
from contextlib import asynccontextmanager
import unittest
from types import SimpleNamespace
from unittest import mock

from bot import gameio, gifting
from bot.gameio import GameTimeoutError, RavenfallResponse
from bot.models import RFChannelSubEvent


def make_town(sub_event=RFChannelSubEvent.NONE):
    return SimpleNamespace(channel_id="gift-test", channel_name="town", sub_event=sub_event)


def finish_preparing_after(town, sleeps: int):
    """An asyncio.sleep that ends the dungeon preparation after a number of sleeps."""
    calls = 0

    async def sleep(_seconds):
        nonlocal calls
        calls += 1
        if calls >= sleeps:
            town.sub_event = RFChannelSubEvent.DUNGEON_READY

    return sleep


class WaitWhileDungeonPreparesTests(unittest.IsolatedAsyncioTestCase):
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


class GetSenderStrTests(unittest.IsolatedAsyncioTestCase):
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


class SendItemsDuringDungeonPreparationTests(unittest.IsolatedAsyncioTestCase):
    async def test_items_are_gifted_once_the_dungeon_is_prepared(self):
        town = make_town(RFChannelSubEvent.DUNGEON_PREPARE)
        item = SimpleNamespace(id="item-id", name="Rune Sword")
        char_items = {"data": [
            {"user_name": "stock", "char_index": 0, "items": [
                {"id": "item-id", "amount": 5, "soulbound": False, "equipped": False},
            ]},
        ]}
        sent_during = []

        async def send_ravenfall(channel, message, timeout=15, forward=True):
            sent_during.append(channel.sub_event)
            return RavenfallResponse(response={"Args": [2]}, response_id="gift", formatted_response="")

        async def never_matches(*_args, **_kwargs):
            await asyncio.Event().wait()

        on_busy = mock.AsyncMock()
        with (
            mock.patch.object(gifting.ravenpy, "search_item", return_value=[(item, 100)]),
            mock.patch.object(gifting, "get_char_items", mock.AsyncMock(return_value=char_items)),
            mock.patch.object(gifting, "get_sender_str", mock.AsyncMock(return_value="sender")),
            mock.patch.object(gifting, "track_item_use", mock.AsyncMock()),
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


class SendCoinsTests(unittest.IsolatedAsyncioTestCase):
    """send_coins gathers coins from several stock characters, one gift each."""

    async def send(self, replies, amount, coins=(10, 10, 10)):
        """Run send_coins with stock characters holding `coins`; `replies` are the gift replies in order."""
        town = make_town()
        char_coins = {"data": [{"user_name": f"stock{i}", "coins": c} for i, c in enumerate(coins)]}
        replies = list(replies)
        gifts_from = []

        async def send_ravenfall(channel, message, timeout=15, forward=True):
            if message == "warmup":
                return RavenfallResponse(response={}, response_id=None, formatted_response="")
            gifts_from.append(message)
            response_id, args = replies.pop(0)
            return RavenfallResponse(response={"Args": args}, response_id=response_id, formatted_response="")

        def gift_item(sender, recipient_user_name, item_name, item_count):
            return sender

        with (
            mock.patch.object(gifting.random, "shuffle", lambda _list: None),
            mock.patch.object(gifting, "get_char_coins", mock.AsyncMock(return_value=char_coins)),
            mock.patch.object(gifting, "get_sender_str", mock.AsyncMock(side_effect=lambda _ch, name: name)),
            mock.patch.object(gifting, "track_coin_use", mock.AsyncMock()),
            mock.patch.object(gifting, "send_ravenfall", send_ravenfall),
            mock.patch.object(gifting.RavenBotTemplates, "query_resources", return_value="warmup"),
            mock.patch.object(gifting.RavenBotTemplates, "gift_item", side_effect=gift_item),
        ):
            await gifting.send_coins("viewer", town, amount)
        return gifts_from

    async def test_a_failed_gift_after_a_success_moves_on_to_the_next_character(self):
        gifts_from = await self.send(
            [("gift_coins", ["viewer", 10]), ("something_else", []), ("gift_coins", ["viewer", 5])],
            amount=15,
        )
        self.assertEqual(gifts_from, ["stock0", "stock1", "stock2"])

    async def test_running_out_reports_what_was_sent(self):
        with self.assertRaises(gifting.PartialSendError) as caught:
            await self.send(
                [("gift_coins", ["viewer", 10]), ("gift_coins", ["viewer", 4]), ("something_else", [])],
                amount=25,
            )
        self.assertEqual(caught.exception.items_sent, 14)

    async def test_recipient_leaving_reports_what_was_sent(self):
        with self.assertRaises(gifting.RecipientNotFoundError) as caught:
            await self.send(
                [("gift_coins", ["viewer", 10]), ("gift_player_not_found", [])],
                amount=20,
            )
        self.assertEqual(caught.exception.items_sent, 10)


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
