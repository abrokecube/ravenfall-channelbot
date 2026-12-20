import unittest
from collections import deque
from unittest import mock

from ravenpy import experience_for_level

from bot import ravenfallchannel
from bot.questexp import RewardExp, exp_percent, find_reward_exp, without_exp_percent
from bot.ravenfallchannel import RFChannel
from bot.ravenfallloc import TranslatedString
from shared_loc import shared_localization
from tests.async_case import AsyncTestCase
from tests.fake_chat import chat_manager

QUEST_TAKEN = "Quest taken: {quest}. Reward: {reward}."
REWARD = "66,550 coins and 30,788,099 Gathering exp"


def player(level: int, skill: str = "gathering") -> dict:
    return {"name": "a", "stats": {skill: {"level": level, "currentvalue": level, "maxlevel": level, "experience": 0}}}


class FindRewardExp(unittest.TestCase):
    def test_reads_the_amount_and_skill(self):
        self.assertEqual(find_reward_exp(["Gather 1,680 times", REWARD]), RewardExp(30788099, "gathering"))

    def test_none_without_exp(self):
        self.assertIsNone(find_reward_exp(["Gather 1,680 times", "66,550 coins", 3]))

    def test_skips_the_exp_in_an_exp_quests_task(self):
        args = ["Gain 28,402,852 Strength exp", "7,970 coins and 1,000 Strength exp"]
        self.assertEqual(find_reward_exp(args), RewardExp(1000, "strength"))


class ExpPercent(unittest.TestCase):
    def test_share_of_the_current_level(self):
        expected = f"{30788099 / experience_for_level(101):.2%}"
        self.assertEqual(exp_percent(RewardExp(30788099, "gathering"), player(100)), expected)

    def test_none_without_the_player_or_skill(self):
        reward = RewardExp(100, "gathering")
        self.assertIsNone(exp_percent(reward, None))
        self.assertIsNone(exp_percent(reward, {}))
        self.assertIsNone(exp_percent(reward, player(10, "mining")))


class WithoutExpPercent(unittest.TestCase):
    def test_removes_the_bracketed_part(self):
        self.assertEqual(without_exp_percent("Reward: {reward} (+{expPercent})."), "Reward: {reward}.")
        self.assertEqual(
            without_exp_percent("{event} quest today: {quest} ({reward} (+{expPercent})). Take it."),
            "{event} quest today: {quest} ({reward}). Take it.",
        )
        self.assertEqual(without_exp_percent("Reward: {reward} ({expPercent} of a level)"), "Reward: {reward}")

    def test_none_when_the_percentage_is_not_bracketed_alone(self):
        self.assertIsNone(without_exp_percent("Reward: {reward}, +{expPercent}"))
        self.assertIsNone(without_exp_percent("Reward: ({reward}, +{expPercent})"))

    def test_unchanged_without_a_percentage(self):
        self.assertEqual(without_exp_percent("Reward: {reward}."), "Reward: {reward}.")


class Translation(AsyncTestCase):
    def make_town(self, translation: str, found, extra: dict | None = None) -> RFChannel:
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
        town.get_player = mock.AsyncMock(return_value=found)
        strings = {"quest_taken": TranslatedString("quest_taken", [translation])}
        for key, text in (extra or {}).items():
            strings[key] = TranslatedString(key, [text])
        patch = mock.patch.dict(town.rfloc.translated_strings, strings)
        patch.start()
        self.addCleanup(patch.stop)
        return town

    async def translate(self, town: RFChannel, reward: str = REWARD) -> str:
        message = {
            "Identifier": "message",
            "Format": QUEST_TAKEN,
            "Args": ["Gather 1,680 times", reward],
            "CorrelationId": "",
            "Recipent": {"Platform": "twitch", "PlatformUserName": "a", "PlatformId": "1", "CharacterId": "c"},
        }
        out = await town.process_ravenfall_message(message, None)
        return out["Format"]

    async def test_fills_the_percentage(self):
        town = self.make_town("Reward: {reward} ({expPercent} of a level)", player(100))
        expected = f"{30788099 / experience_for_level(101):.2%}"
        self.assertEqual(await self.translate(town), f"Reward: {REWARD} ({expected} of a level)")
        town.get_player.assert_awaited_once_with("a")

    async def test_unknown_when_the_player_cannot_be_read(self):
        town = self.make_town("Reward: {reward} ({expPercent})", None)
        self.assertEqual(await self.translate(town), f"Reward: {REWARD} (?%)")

    async def test_no_query_when_the_translation_does_not_use_it(self):
        town = self.make_town("Reward: {reward}", player(100))
        self.assertEqual(await self.translate(town), f"Reward: {REWARD}")
        town.get_player.assert_not_awaited()

    async def test_no_exp_translation_when_the_reward_has_no_exp(self):
        town = self.make_town("Reward: {reward} ({expPercent})", player(100), {"quest_taken_no_exp": "Reward: {reward}!"})
        books = "22,240 coins and a stack of 2 Small Gathering Books"
        self.assertEqual(await self.translate(town, books), f"Reward: {books}!")
        town.get_player.assert_not_awaited()

    async def test_no_exp_translation_not_used_when_the_reward_has_exp(self):
        town = self.make_town("Reward: {reward} ({expPercent})", None, {"quest_taken_no_exp": "Reward: {reward}!"})
        self.assertEqual(await self.translate(town), f"Reward: {REWARD} (?%)")

    async def test_drops_the_percentage_without_a_no_exp_translation(self):
        town = self.make_town("Reward: {reward} (+{expPercent}).", player(100))
        books = "22,090 coins and a stack of 2 Small Gathering Books"
        self.assertEqual(await self.translate(town, books), f"Reward: {books}.")
        self.assertEqual(await self.translate(town, "500 coins"), "Reward: 500 coins.")
        town.get_player.assert_not_awaited()

    async def test_game_text_when_the_percentage_cannot_be_dropped(self):
        town = self.make_town("Reward: {reward}, +{expPercent}", player(100))
        self.assertEqual(await self.translate(town, "500 coins"), "Quest taken: Gather 1,680 times. Reward: 500 coins.")

    async def test_plain_translation_without_a_no_exp_one(self):
        town = self.make_town("Reward: {reward}.", player(100))
        self.assertEqual(await self.translate(town, "500 coins"), "Reward: 500 coins.")


if __name__ == "__main__":
    unittest.main()
