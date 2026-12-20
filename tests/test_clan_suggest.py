import unittest
from collections import deque
from unittest import mock

from bot import ravenfallchannel
from bot.ravenfallchannel import RFChannel
from shared_loc import shared_localization
from tests.async_case import AsyncTestCase
from tests.fake_chat import chat_manager

CLAN_JOIN_FAIL = "You are not able to join that clan at this moment."


class ClanSuggest(AsyncTestCase):
    def make_town(self, clan_name="hexahedrons") -> RFChannel:
        town = RFChannel.__new__(RFChannel)
        town.manager = chat_manager()
        town.channel_name = "town"
        town.rfloc = shared_localization()
        town.named_observes = deque()
        town.auto_end_ravebridge = False
        town.ravenfall_loc_strings_path = None
        town.scroll_uses = deque()
        town.ravenbot_prefixes = ("!",)
        town.clan_name = clan_name
        town.record_character = mock.AsyncMock()
        town.process_auto_raid_sessionless = mock.AsyncMock()
        town.send_chat_message = mock.AsyncMock()
        return town

    async def run_message(self, town: RFChannel, fmt: str):
        message = {
            "Identifier": "message",
            "Format": fmt,
            "Args": [],
            "CorrelationId": "msg-1",
            "Recipent": {"Platform": "twitch", "PlatformUserName": "a", "PlatformId": "1", "CharacterId": "c"},
        }
        with mock.patch.object(ravenfallchannel, "CLAN_SUGGEST_DELAY", 0):
            out = await town.process_ravenfall_message(message, None)
            for _ in range(5):
                await ravenfallchannel.asyncio.sleep(0)
        return out

    async def test_failed_join_suggests_the_clan(self):
        town = self.make_town("cubes")
        out = await self.run_message(town, CLAN_JOIN_FAIL)
        self.assertEqual(out["Format"], CLAN_JOIN_FAIL)
        town.send_chat_message.assert_awaited_once_with(
            "Join my clan with !clan join cubes", reply_id="msg-1", ignore_error=True
        )

    async def test_empty_clan_name_says_nothing(self):
        town = self.make_town("")
        await self.run_message(town, CLAN_JOIN_FAIL)
        town.send_chat_message.assert_not_awaited()

    async def test_other_messages_say_nothing(self):
        town = self.make_town()
        await self.run_message(town, "You're not part of a clan.")
        town.send_chat_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
