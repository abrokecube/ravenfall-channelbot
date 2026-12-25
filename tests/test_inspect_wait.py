import asyncio
import unittest
from unittest import mock

from bot import ravenfallchannel
from bot.chatmessage import TownMessage
from bot.config import TWITCH
from bot.ravenfallchannel import RFChannel
from tests.async_case import AsyncTestCase
from tests.fake_chat import chat_manager

LINK = {"Identifier": "message", "Format": "https://www.ravenfall.stream/inspect/abc", "CorrelationId": "msg-1"}


def make_town(player) -> RFChannel:
    town = RFChannel.__new__(RFChannel)
    town.manager = chat_manager()
    town.channel_name = "town"
    town.middleman_connection_id = "conn"
    town.send_chat_message = mock.AsyncMock()
    town.get_player = mock.AsyncMock(return_value=player)
    return town


def chat(name="a"):
    return TownMessage(TWITCH, "msg-1", "!inspect", "5", name, name)


class InspectWait(AsyncTestCase):
    def setUp(self):
        patcher = mock.patch.multiple(ravenfallchannel, INSPECT_FIRST_WAIT=0.05, INSPECT_GRACE=0.05)
        patcher.start()
        self.addCleanup(patcher.stop)

    def patch_middleman(self, answer_after: float | None):
        async def send_and_wait(connection_id, message, timeout):
            if answer_after is None:
                await asyncio.sleep(0.3)
                return {"timeout": True}
            await asyncio.sleep(answer_after)
            return {"responses": [LINK]}
        send = mock.patch.object(ravenfallchannel.middleman, "send_to_server_and_wait_response", side_effect=send_and_wait)
        client = mock.patch.object(ravenfallchannel.middleman, "send_to_client", new_callable=mock.AsyncMock)
        send.start()
        self.addCleanup(send.stop)
        to_client = client.start()
        self.addCleanup(client.stop)
        return to_client

    async def test_quick_answer_skips_the_query(self):
        to_client = self.patch_middleman(0)
        town = make_town({"name": "a", "id": "abc"})
        await town.answer_inspect(chat(), [])
        to_client.assert_awaited_once()
        town.get_player.assert_not_awaited()
        town.send_chat_message.assert_not_awaited()

    async def test_hung_game_answer_is_posted_late(self):
        to_client = self.patch_middleman(0.2)
        town = make_town({"name": "a", "id": "abc"})
        await town.answer_inspect(chat(), [])
        to_client.assert_awaited_once()
        self.assertIn("abc", to_client.await_args.args[1])
        town.get_player.assert_awaited_once()
        self.assertTrue(town.get_player.await_args.kwargs["fresh"])
        town.send_chat_message.assert_not_awaited()

    async def test_failed_query_still_waits_for_the_game(self):
        to_client = self.patch_middleman(0.2)
        town = make_town(None)
        await town.answer_inspect(chat(), [])
        to_client.assert_awaited_once()
        town.send_chat_message.assert_not_awaited()

    async def test_not_in_town_says_not_playing(self):
        to_client = self.patch_middleman(None)
        town = make_town({})
        await town.answer_inspect(chat(), [])
        to_client.assert_not_awaited()
        town.send_chat_message.assert_awaited_once_with(
            "You are not currently playing. Use !join to start playing!", reply_id="msg-1", ignore_error=True
        )

    async def test_other_player_not_in_town(self):
        self.patch_middleman(None)
        town = make_town({})
        await town.answer_inspect(chat(), ["@B"])
        town.get_player.assert_awaited_once()
        self.assertEqual(town.get_player.await_args.args[0], "B")
        town.send_chat_message.assert_awaited_once_with(
            "The user you are trying to inspect is not currently playing.", reply_id="msg-1", ignore_error=True
        )

    async def test_in_town_but_no_answer_sends_the_link(self):
        self.patch_middleman(None)
        town = make_town({"name": "a", "id": "abc"})
        await town.answer_inspect(chat(), [])
        town.send_chat_message.assert_awaited_once_with(
            "https://www.ravenfall.stream/inspect/abc", reply_id="msg-1", ignore_error=True
        )


if __name__ == "__main__":
    unittest.main()
