import unittest
from collections import deque
from unittest import mock

from bot import ravenfallchannel
from bot.ravenfallchannel import RFChannel
from shared_loc import shared_localization
from tests.async_case import AsyncTestCase
from tests.fake_chat import chat_manager

ITEM_USE = "{name} is used for: {list}"


class ItemUses(AsyncTestCase):
    def make_town(self) -> RFChannel:
        town = RFChannel.__new__(RFChannel)
        town.manager = chat_manager()
        town.channel_name = "town"
        town.rfloc = shared_localization()
        town.named_observes = deque()
        town.auto_end_ravebridge = False
        town.ravenfall_loc_strings_path = "strings.yaml"
        town.scroll_uses = deque()
        town.record_character = mock.AsyncMock()
        town.process_auto_raid_sessionless = mock.AsyncMock()
        return town

    async def uses(self, recipes: list[str], paste_url="https://paste/x") -> tuple[str, mock.AsyncMock]:
        message = {
            "Identifier": "message",
            "Format": ITEM_USE,
            "Args": ["Linen", ", ".join(recipes)],
            "CorrelationId": "",
            "Recipent": {"Platform": "twitch", "PlatformUserName": "a", "PlatformId": "1", "CharacterId": "c"},
        }
        upload = mock.AsyncMock(return_value=paste_url)
        with mock.patch.object(ravenfallchannel.utils, "upload_to_bin", upload):
            out = await self.make_town().process_ravenfall_message(message, None)
        return out["Format"], upload

    async def test_short_list_is_left_alone(self):
        text, upload = await self.uses(["A", "B", "C"])
        self.assertEqual(text, "Linen is used for: A, B, C")
        upload.assert_not_awaited()

    async def test_long_list_shows_five_and_a_paste(self):
        recipes = [f"Item {i}" for i in range(40)]
        text, upload = await self.uses(recipes)
        self.assertEqual(text, "Linen is used for: Item 0, Item 1, Item 2, Item 3, Item 4 and 35 more ✦ https://paste/x")
        pasted = upload.await_args.args[0]
        self.assertTrue(pasted.startswith("Linen is used for (40 recipes):"))
        self.assertIn("\nItem 39", pasted)

    async def test_failed_upload_still_shortens(self):
        text, _ = await self.uses([f"Item {i}" for i in range(8)], paste_url=None)
        self.assertEqual(text, "Linen is used for: Item 0, Item 1, Item 2, Item 3, Item 4 and 3 more")


if __name__ == "__main__":
    unittest.main()
