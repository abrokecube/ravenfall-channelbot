import asyncio
import unittest
from collections import deque
from unittest import mock

from bot import chatbursts
from bot.chatbursts import CHAT_LIMIT, BurstEntry, ChatBursts, chat_length
from bot.ravenfallchannel import RFChannel
from shared_loc import shared_localization
from tests.async_case import AsyncTestCase
from utils.utils import unping
from tests.fake_chat import chat_manager

STREAK_EGG = "{player} has played {days} days in a row and found a {egg}! !pets hatch puts it in the stable to warm."
NEST_EGG = "{player} came across a {egg} while gathering (Nest Finder)! !pets hatch puts it in the stable to warm."
ACHIEVEMENT = "Achievement: {achievement} ({medal})! New title: {title}. Wear it with !title."
SECRET = "Secret achievement: {achievement}! New title: {title}. Wear it with pride (!title)."
ARRIVED = "You have arrived at your destination, {islandName}!"
RAID_WON = "Victorious!! The raid boss was slain and yielded {itemCount} item treasures!"
DIG = "{player} found {thing}! ({progress}/{amount})"
PIRATES_HELD = "The pirates are beaten back from the banana island! {kills} pirates fell. The defenders share the pirates' chest."
TREASURE_ITEM = "{player} found a {item} in the pirates' treasure!"

TRANSCRIPT = [
    ("knoxdiver", "Penguin Egg"), ("shinedcube", "Goose Egg"), ("lcddem", "Wolf Pup Egg"),
    ("glorpedcube", "Boar Egg"), ("fiddledcube", "Bomb Egg"), ("danonamission", "Lion Egg"),
    ("earthedcube", "Wolf Pup Egg"), ("numbedcube", "Wolf Pup Egg"), ("puffedcube", "Lamb Egg"),
]


def system(fmt, *args):
    return {
        "Identifier": "message", "Format": fmt, "Args": list(args), "CorrelationId": "",
        "Recipent": {"Platform": "system", "PlatformUserName": "", "PlatformId": "", "CharacterId": ""},
    }


def reply(user, fmt, *args):
    return {
        "Identifier": "message", "Format": fmt, "Args": list(args), "CorrelationId": "",
        "Recipent": {"Platform": "twitch", "PlatformUserName": user, "PlatformId": "1", "CharacterId": "c"},
    }


class Bursts(AsyncTestCase):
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
        self.sent = []

        async def send(text):
            self.sent.append(text)

        town.chat_bursts = ChatBursts(send, town="town", quiet=0.05, max_hold=0.5,
                                      drop_quiet=0.05, drop_quiet_with_header=0.4, drop_max_hold=3)
        return town

    async def feed(self, town, *messages):
        return [await town.process_ravenfall_message(m, None) for m in messages]

    def upload(self, url="https://paste/x"):
        return mock.patch.object(chatbursts.utils, "upload_to_bin", mock.AsyncMock(return_value=url))

    async def test_transcript_becomes_one_line(self):
        town = self.make_town()
        outs = await self.feed(town, *[system(STREAK_EGG, p, 7, egg) for p, egg in TRANSCRIPT])
        self.assertTrue(all(o == {"block": True} for o in outs))
        await town.chat_bursts.flush()
        finds = ", ".join(f"{unping(p)} ({egg})" for p, egg in TRANSCRIPT)
        self.assertEqual(self.sent, [
            f"Pet eggs! 7 days in a row: {finds}. !pets hatch puts them in the stable to warm."
        ])
        self.assertNotIn("knoxdiver", self.sent[0])

    async def test_streaks_and_nest_finder_get_their_own_clauses(self):
        town = self.make_town()
        await self.feed(town, system(STREAK_EGG, "aaaaaa", 7, "Goose Egg"),
                        system(STREAK_EGG, "bbbbbb", 21, "Lamb Egg"),
                        system(NEST_EGG, "cccccc", "Boar Egg"))
        await town.chat_bursts.flush()
        self.assertEqual(self.sent, [
            f"Pet eggs! 7 days in a row: {unping('aaaaaa')} (Goose Egg); 21 days in a row: {unping('bbbbbb')} "
            f"(Lamb Egg); Nest Finder: {unping('cccccc')} (Boar Egg). !pets hatch puts them in the stable to warm."
        ])

    async def test_one_egg_goes_out_as_it_is_with_the_name_unpinged(self):
        town = self.make_town()
        await self.feed(town, system(STREAK_EGG, "knoxdiver", 7, "Penguin Egg"))
        await town.chat_bursts.flush()
        self.assertEqual(self.sent, [
            f"{unping('knoxdiver')} has played 7 days in a row and found a Penguin Egg! "
            "!pets hatch puts it in the stable to warm."
        ])

    async def test_achievements_group_by_achievement(self):
        town = self.make_town()
        await self.feed(town,
                        reply("aaaaaa", ACHIEVEMENT, "Raider", "Gold", "the Raider"),
                        reply("bbbbbb", ACHIEVEMENT, "Raider", "Gold", "the Raider"),
                        reply("cccccc", SECRET, "Nibbled", "the Nibbled"))
        await town.chat_bursts.flush()
        self.assertEqual(self.sent, [
            f'Achievements! Raider (Gold), title "the Raider": {unping("aaaaaa")} and {unping("bbbbbb")}; '
            f'secret achievement Nibbled, title "the Nibbled": {unping("cccccc")}. Wear new titles with !title.'
        ])

    async def test_one_achievement_names_its_player(self):
        town = self.make_town()
        await self.feed(town, reply("aaaaaa", ACHIEVEMENT, "Raider", "Gold", "the Raider"))
        await town.chat_bursts.flush()
        self.assertEqual(self.sent, [
            f"{unping('aaaaaa')}, Achievement: Raider (Gold)! New title: the Raider. Wear it with !title."
        ])

    async def test_arrivals_are_grouped_and_pinged(self):
        town = self.make_town()
        await self.feed(town, reply("aaaaaa", ARRIVED, "Kyo"), reply("bbbbbb", ARRIVED, "Kyo"),
                        reply("cccccc", ARRIVED, "Heim"))
        await town.chat_bursts.flush()
        self.assertEqual(self.sent, [
            "@aaaaaa and @bbbbbb have arrived at Kyo; @cccccc has arrived at Heim."
        ])

    async def test_drops_join_the_victory_line(self):
        town = self.make_town()
        await self.feed(town, system(RAID_WON, "3"),
                        system("Rune Sword was found by aaaaaa and bbbbbb. "),
                        system("Dragon Scale was found by cccccc."))
        await town.chat_bursts.flush()
        self.assertEqual(self.sent, [
            "Victorious!! The raid boss was slain and yielded 3 item treasures! Found: Rune Sword "
            f"({unping('aaaaaa')} and {unping('bbbbbb')}), Dragon Scale ({unping('cccccc')})."
        ])

    async def test_a_victory_with_no_drops_is_sent_alone(self):
        town = self.make_town()
        await self.feed(town, system(RAID_WON, "3"))
        await town.chat_bursts.flush()
        self.assertEqual(self.sent, ["Victorious!! The raid boss was slain and yielded 3 item treasures!"])

    def raid_drops(self):
        players = [f"player{i:03}" for i in range(120)]
        items = ["Rune Sword", "Dragon Scale", "Gold Nugget", "Ruby"]
        messages, line = [], ""
        for n, item in enumerate(items):
            part = f"{item} was found by {', '.join(players[n * 30:n * 30 + 29])} and {players[n * 30 + 29]}. "
            if line and len(line) + len(part) >= 475:
                messages.append(line.strip())
                line = ""
            line += part
        messages.append(line)
        return messages, players

    async def test_a_big_drop_list_goes_to_a_paste(self):
        town = self.make_town()
        messages, players = self.raid_drops()
        with self.upload() as upload:
            await self.feed(town, system(RAID_WON, "120"), *[system(m) for m in messages])
            await town.chat_bursts.flush()
        self.assertEqual(self.sent, [
            "Victorious!! The raid boss was slain and yielded 120 item treasures! Full list: https://paste/x"
        ])
        pasted = upload.await_args.args[0]
        self.assertTrue(upload.await_args.kwargs["markdown"])
        self.assertIn("120 items dropped across 120 players.", pasted)
        self.assertIn("## By item", pasted)
        self.assertIn("| Rune Sword | 30 |", pasted)
        self.assertIn("| player119 | Ruby |", pasted)
        self.assertNotIn("\U000e0000", pasted)

    async def test_burst_paste_summaries_avoid_redundant_counts(self):
        egg_same = chatbursts.format_eggs([
            BurstEntry("pet_streak_egg", {"player": "a", "days": 7, "egg": "Goose Egg"}, ""),
            BurstEntry("pet_streak_egg", {"player": "b", "days": 7, "egg": "Lamb Egg"}, ""),
        ])
        self.assertTrue(egg_same.paste.startswith("2 players found pet eggs."))
        self.assertTrue(egg_same.summary.endswith("Full list:"))

        egg_multi = chatbursts.format_eggs([
            BurstEntry("pet_egg_found", {"player": "a", "egg": "Goose Egg"}, ""),
            BurstEntry("pet_egg_found", {"player": "a", "egg": "Lamb Egg"}, ""),
        ])
        self.assertTrue(egg_multi.paste.startswith("2 pet eggs found by 1 player."))

        ach_same = chatbursts.format_achievements([
            BurstEntry("achievement", {"player": "a", "achievement": "Raider", "medal": "Gold", "title": ""}, ""),
            BurstEntry("achievement", {"player": "b", "achievement": "Raider", "medal": "Gold", "title": ""}, ""),
        ])
        self.assertEqual(ach_same.summary, "2 players unlocked achievements! Wear new titles with !title. Full list:")

        pets_one_action = chatbursts.format_pets([
            BurstEntry("pet_hatched", {"player": "a", "egg": "Goose Egg", "kind": "Goose"}, ""),
            BurstEntry("pet_hatched", {"player": "b", "egg": "Lamb Egg", "kind": "Lamb"}, ""),
        ])
        self.assertEqual(pets_one_action.summary, "2 battle pets hatched! Full list:")

    async def test_a_failed_paste_splits_the_line(self):
        town = self.make_town()
        messages, players = self.raid_drops()
        with self.upload(None):
            await self.feed(town, system(RAID_WON, "120"), *[system(m) for m in messages])
            await town.chat_bursts.flush()
        self.assertGreater(len(self.sent), 1)
        self.assertTrue(all(chat_length(s) <= CHAT_LIMIT for s in self.sent))
        self.assertIn(unping("player119"), " ".join(self.sent))

    async def test_repeated_announcements_are_held_from_the_third(self):
        town = self.make_town()
        outs = await self.feed(town, *[system(DIG, f"digger{i}", "a coin", i, 9) for i in range(5)])
        self.assertNotEqual(outs[0], {"block": True})
        self.assertNotEqual(outs[1], {"block": True})
        self.assertEqual(outs[2:], [{"block": True}] * 3)
        await town.chat_bursts.flush()
        self.assertEqual(self.sent, [" ✦ ".join(f"{unping(f'digger{i}')} found a coin! ({i}/9)" for i in range(2, 5))])

    async def test_identical_repeats_are_counted(self):
        town = self.make_town()
        await self.feed(town, *[system(DIG, "digger", "a coin", 1, 9) for _ in range(4)])
        await town.chat_bursts.flush()
        self.assertEqual(self.sent, [f"{unping('digger')} found a coin! (1/9) (×2)"])

    async def test_replies_are_never_held_as_repeats(self):
        town = self.make_town()
        outs = await self.feed(town, *[reply(f"u{i}", DIG, "x", "a coin", 1, 9) for i in range(5)])
        self.assertFalse(any(o == {"block": True} for o in outs))

    async def test_a_burst_goes_out_after_a_quiet_moment(self):
        town = self.make_town()
        await self.feed(town, system(STREAK_EGG, "aaaaaa", 7, "Goose Egg"), system(STREAK_EGG, "bbbbbb", 7, "Lamb Egg"))
        self.assertEqual(self.sent, [])
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(town.chat_bursts.bursts, {})

    async def test_slow_drops_wait_for_the_announced_count(self):
        town = self.make_town()
        await self.feed(town, system(RAID_WON, "4"), system("Rune Sword was found by aaaaaa and bbbbbb."))
        await asyncio.sleep(0.2)  # a stall longer than the quiet time without a victory line
        await self.feed(town, system("Ruby was found by cccccc."))
        await asyncio.sleep(0.2)
        self.assertEqual(self.sent, [])
        await self.feed(town, system("Gold Nugget was found by dddddd."))
        await asyncio.sleep(0.05)  # the 4th drop completes it, well before the quiet time
        self.assertEqual(len(self.sent), 1)
        self.assertIn("yielded 4 item treasures! Found: Rune Sword", self.sent[0])
        self.assertIn(f"Gold Nugget ({unping('dddddd')})", self.sent[0])

    async def test_missing_drops_go_out_after_the_long_quiet(self):
        town = self.make_town()
        await self.feed(town, system(RAID_WON, "9"), system("Ruby was found by cccccc."))
        await asyncio.sleep(0.2)
        self.assertEqual(self.sent, [])
        await asyncio.sleep(0.4)
        self.assertEqual(len(self.sent), 1)

    async def test_a_new_victory_starts_a_new_burst(self):
        town = self.make_town()
        await self.feed(town, system(RAID_WON, "5"), system("Ruby was found by cccccc."),
                        system(RAID_WON, "1"), system("Rune Sword was found by aaaaaa."))
        await asyncio.sleep(0.05)
        self.assertEqual(self.sent, [
            f"Victorious!! The raid boss was slain and yielded 5 item treasures! Found: Ruby ({unping('cccccc')}).",
            f"Victorious!! The raid boss was slain and yielded 1 item treasures! Found: Rune Sword ({unping('aaaaaa')}).",
        ])

    async def test_drops_without_a_victory_line_wait_for_quiet(self):
        town = self.make_town()
        await self.feed(town, system("Ruby was found by cccccc."))
        await asyncio.sleep(0.02)
        await self.feed(town, system("Rune Sword was found by aaaaaa."))
        await asyncio.sleep(0.2)
        self.assertEqual(self.sent, [
            f"Item drops for 2 players! Found: Ruby ({unping('cccccc')}), Rune Sword ({unping('aaaaaa')})."
        ])

    async def test_pirate_treasure_joins_the_victory_line(self):
        town = self.make_town()
        outs = await self.feed(town, system(PIRATES_HELD, "69"))
        await asyncio.sleep(0.02)  # the items come about half a second after the line
        outs += await self.feed(town, *[system(TREASURE_ITEM, p, item) for p, item in (
            ("aaaaaa", "Bananarang"), ("bbbbbb", "Golden Banana"), ("cccccc", "Bananarang"),
            ("dddddd", "Golden Banana"), ("eeeeee", "Monkey Pet"))])
        self.assertTrue(all(o == {"block": True} for o in outs))
        await asyncio.sleep(0.2)
        self.assertEqual(self.sent, [
            "The pirates are beaten back from the banana island! 69 pirates fell. The defenders share the "
            f"pirates' chest. Found: Bananarang ({unping('aaaaaa')} and {unping('cccccc')}), Golden Banana "
            f"({unping('bbbbbb')} and {unping('dddddd')}), Monkey Pet ({unping('eeeeee')})."
        ])

    async def test_a_lone_treasure_goes_out_as_it_is(self):
        town = self.make_town()
        await self.feed(town, system(TREASURE_ITEM, "aaaaaa", "Bananarang"))
        await asyncio.sleep(0.2)
        self.assertEqual(self.sent, [f"{unping('aaaaaa')} found a Bananarang in the pirates' treasure!"])

    async def test_pirates_held_with_no_treasure_is_sent_alone(self):
        town = self.make_town()
        await self.feed(town, system(PIRATES_HELD, "12"))
        await asyncio.sleep(0.2)
        self.assertEqual(self.sent, [
            "The pirates are beaten back from the banana island! 12 pirates fell. The defenders share the pirates' chest."
        ])

    async def test_dug_treasure_without_a_victory_line(self):
        town = self.make_town()
        await self.feed(town, system(TREASURE_ITEM, "aaaaaa", "Bananarang"),
                        system(TREASURE_ITEM, "bbbbbb", "Golden Banana"))
        await town.chat_bursts.flush()
        self.assertEqual(self.sent, [
            f"Treasure for 2 players! Found: Bananarang ({unping('aaaaaa')}), Golden Banana ({unping('bbbbbb')})."
        ])

    async def test_cancel_drops_what_is_held(self):
        town = self.make_town()
        await self.feed(town, system(STREAK_EGG, "aaaaaa", 7, "Goose Egg"))
        town.chat_bursts.cancel()
        await asyncio.sleep(0.1)
        self.assertEqual(self.sent, [])


class DropCallback(AsyncTestCase):
    def entries(self, *raws):
        return [BurstEntry(key="item_drops", args={}, text="", raw=r) for r in raws]

    async def test_on_drops_runs_once_per_burst(self):
        seen, sent = [], []

        async def send(text):
            sent.append(text)

        bursts = ChatBursts(send, drop_quiet=0.05, on_drops=lambda entries: seen.append(list(entries)))
        for e in self.entries("Ruby was found by aaa.", "Emerald was found by bbb."):
            bursts.add("drops", e)
        bursts.add("eggs", self.entries("x")[0])
        await asyncio.sleep(0.3)
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(seen[0]), 2)
        self.assertEqual(len(sent), 1)  # the drops line; a lone egg with no text sends nothing

    async def test_on_drops_runs_when_the_line_is_silenced(self):
        seen, sent = [], []

        async def send(text):
            sent.append(text)

        bursts = ChatBursts(send, on_drops=lambda entries: seen.append(entries))
        with mock.patch.object(bursts, "combine", return_value=chatbursts.Combined("", "", "", "")):
            await bursts.send_burst("drops", self.entries("Ruby was found by aaa."))
        self.assertEqual((len(seen), sent), (1, []))

    async def test_on_drops_runs_from_flush(self):
        seen = []
        bursts = ChatBursts(mock.AsyncMock(), drop_quiet=60, on_drops=lambda entries: seen.append(entries))
        bursts.add("drops", self.entries("Ruby was found by aaa.")[0])
        await bursts.flush()
        self.assertEqual(len(seen), 1)

    async def test_a_failing_callback_does_not_stop_the_line(self):
        sent = []

        async def send(text):
            sent.append(text)

        def boom(entries):
            raise RuntimeError("no")

        bursts = ChatBursts(send, on_drops=boom)
        await bursts.send_burst("drops", self.entries("Ruby was found by aaa."))
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
