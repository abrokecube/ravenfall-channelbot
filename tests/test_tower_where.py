import unittest
from collections import deque
from unittest import mock

from bot import ravenfallchannel
from bot.ravenfallchannel import RFChannel
from shared_loc import shared_localization
from tests.async_case import AsyncTestCase
from tests.fake_chat import chat_manager

BUSY_IN_TOWER = "You cannot do that while in the tower. Use !tower leave to come back first."


def player_row(**extra) -> dict:
    row = {"name": "a", "restedtime": 0, "intower": True}
    row.update(extra)
    return row


class TowerWhere(AsyncTestCase):
    def make_town(self, player=None) -> RFChannel:
        town = RFChannel.__new__(RFChannel)
        town.manager = chat_manager()
        town.channel_name = "town"
        town.rfloc = shared_localization()
        town.named_observes = deque()
        town.island_info_requests = deque(maxlen=50)
        town.auto_end_ravebridge = False
        town.ravenfall_loc_strings_path = None
        town.scroll_uses = deque()
        town.ravenbot_prefixes = ("!",)
        town.record_character = mock.AsyncMock()
        town.process_auto_raid_sessionless = mock.AsyncMock()
        town.send_chat_message = mock.AsyncMock()
        town.get_player = mock.AsyncMock(return_value=player)
        return town

    async def run_message(self, town: RFChannel, fmt: str):
        message = {
            "Identifier": "message",
            "Format": fmt,
            "Args": [],
            "CorrelationId": "msg-1",
            "Recipent": {"Platform": "twitch", "PlatformUserName": "a", "PlatformId": "1", "CharacterId": "c"},
        }
        out = await town.process_ravenfall_message(message, None)
        for _ in range(5):
            await ravenfallchannel.asyncio.sleep(0)
        return out

    async def test_where_in_tower_says_the_floor(self):
        town = self.make_town(player_row(towerfloor=12))
        town.island_info_requests.append("msg-1")
        with mock.patch.object(ravenfallchannel, "GameCharacter") as character:
            character.return_value.place_text.return_value = "on tower floor 12"
            out = await self.run_message(town, BUSY_IN_TOWER)
        self.assertEqual(out, {"block": True})
        town.get_player.assert_awaited_once_with("a")
        town.send_chat_message.assert_awaited_once_with(
            "You are on tower floor 12. Use !tower leave to come back.", reply_id="msg-1", ignore_error=True
        )

    async def test_where_without_player_row_says_the_tower(self):
        town = self.make_town(None)
        town.island_info_requests.append("msg-1")
        out = await self.run_message(town, BUSY_IN_TOWER)
        self.assertEqual(out, {"block": True})
        town.send_chat_message.assert_awaited_once_with(
            "You are in the tower. Use !tower leave to come back.", reply_id="msg-1", ignore_error=True
        )

    async def test_other_commands_keep_the_game_reply(self):
        town = self.make_town(player_row())
        out = await self.run_message(town, BUSY_IN_TOWER)
        self.assertEqual(out["Format"], BUSY_IN_TOWER)
        town.send_chat_message.assert_not_awaited()

    async def test_ravenbot_where_is_remembered(self):
        town = self.make_town()
        town.record_user = mock.AsyncMock()
        town.record_sender_data = mock.AsyncMock()
        message = {
            "Identifier": "island_info",
            "CorrelationId": "msg-1",
            "Sender": {"PlatformId": "1", "Username": "a", "Color": "#000000", "DisplayName": "a"},
        }
        await town.process_ravenbot_message(message, None)
        self.assertIn("msg-1", town.island_info_requests)


if __name__ == "__main__":
    unittest.main()
