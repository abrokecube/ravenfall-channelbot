"""Auto join refunds (bot/autojoinrefund.py), what towns record, and !autorefund (bot/cogs/autojoin_refund.py)."""

import asyncio
import unittest
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot import autojoinrefund
from bot.autojoinrefund import (
    CLAIM_LIMIT, DUNGEON, RAID, AutoJoinTracker, Balance, ClaimResult, Joiner, LimitReached, NothingToClaim,
    TotalBalance, TownLimitReached, announced_count, auto_counter, auto_joined, available_after, balance,
    balance_text, claim,
    format_event_counts, limit_text, price, purge_old_refunds, record_refunds, sent_text, total_balance,
    total_balance_text,
)
from bot.cogs import autojoin_refund as cog_module
from bot.cogs.autojoin_refund import AutoJoinRefundCog
from bot.commands.dispatchers import CommandDispatcher, TwitchRedeemDispatcher
from bot.commands.enums import EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import MessageEvent
from bot.commands.exceptions import CheckFailure
from bot.commands.global_context import GlobalContext
from bot.gameio import CouldNotSendItemsError, OutOfItemsError, PartialSendError, RecipientNotFoundError
from bot.ravenfallchannel import RFChannel
from database.models import AutoJoinRefund, AutoJoinRefundClaim, Base, Character, User
from shared_loc import shared_localization
from tests.async_case import AsyncTestCase
from tests.fake_chat import chat_manager

NOW = datetime(2026, 12, 9, 12, 0, 0)


class DBCase(AsyncTestCase):
    """A fresh in-memory database behind `autojoinrefund.get_async_session`."""

    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(self.engine) as session:
                try:
                    yield session
                    await session.commit()
                except BaseException:
                    await session.rollback()
                    raise

        self.patch = mock.patch.object(autojoinrefund, "get_async_session", session_factory)
        self.patch.start()

    async def asyncTearDown(self):
        self.patch.stop()
        await self.engine.dispose()

    async def refunds(self) -> list[AutoJoinRefund]:
        async with AsyncSession(self.engine) as session:
            return list((await session.execute(select(AutoJoinRefund).order_by(AutoJoinRefund.id))).scalars())

    async def claims(self) -> list[AutoJoinRefundClaim]:
        async with AsyncSession(self.engine) as session:
            return list((await session.execute(
                select(AutoJoinRefundClaim).order_by(AutoJoinRefundClaim.id))).scalars())

    async def character(self, char_id: str, twitch_id: int, name: str = "someone"):
        async with AsyncSession(self.engine) as session:
            if await session.get(User, twitch_id) is None:
                session.add(User(twitch_id=twitch_id, name=name))
            session.add(Character(id=char_id, twitch_id=twitch_id))
            await session.commit()

    async def add_refund(self, coins, *, twitch_id="1", char_id="c1", ago=timedelta(hours=1), channel="100",
                         kind=RAID, claim_id=None):
        async with AsyncSession(self.engine) as session:
            session.add(AutoJoinRefund(twitch_id=twitch_id, char_id=char_id, channel_id=channel, kind=kind,
                                       coins=coins, timestamp=NOW - ago, claim_id=claim_id))
            await session.commit()

    async def add_claim(self, coins, *, twitch_id="1", ago=timedelta(hours=1), channel="100"):
        async with AsyncSession(self.engine) as session:
            session.add(AutoJoinRefundClaim(twitch_id=twitch_id, channel_id=channel, coins=coins,
                                            timestamp=NOW - ago))
            await session.commit()


# --- [ prices and counts ] ----------------------------------------------------

class Prices(unittest.TestCase):
    def test_low_levels(self):
        self.assertEqual(price(RAID, 3), 9)
        self.assertEqual(price(DUNGEON, 3), 15)
        self.assertEqual(price(RAID, 0), 0)

    def test_caps(self):
        self.assertEqual(price(RAID, 499), 1_497)
        self.assertEqual(price(RAID, 500), 1_500)
        self.assertEqual(price(RAID, 999), 1_500)
        self.assertEqual(price(DUNGEON, 499), 2_495)
        self.assertEqual(price(DUNGEON, 500), 2_500)
        self.assertEqual(price(DUNGEON, 1200), 2_500)

    def test_announced_counts(self):
        self.assertEqual(announced_count("raid_auto_joined", {"playerNames": "@a, @b, @c"}), 3)
        self.assertEqual(announced_count("dungeon_auto_joined_count", {"playerCount": "12"}), 12)
        self.assertEqual(announced_count("auto_raid_joined", {}), 1)
        self.assertEqual(announced_count("autojoin_raid_joined_counter", {"counter": "4"}), 1)
        self.assertIsNone(announced_count("raid_auto_joined_count", {"playerCount": "many"}))


# --- [ detection ] ------------------------------------------------------------

def player(char_id, name, level, *, raid=False, dungeon=False, auto_raid=None, auto_dungeon=None):
    row = {"id": char_id, "name": name, "inraid": raid, "indungeon": dungeon, "stats": {"combatlevel": level}}
    if auto_raid is not None or auto_dungeon is not None:
        # v0.9.8.4a: AutoJoin.Raid, AutoJoin.Dungeon, ...
        row["autojoin"] = {"raid": auto_raid or 0, "dungeon": auto_dungeon or 0, "tower": False, "rest": False}
    return row


class Counters(unittest.TestCase):
    def test_reading_the_columns(self):
        self.assertEqual(auto_counter(player("a", "a", 1, auto_raid=-1, auto_dungeon=3), RAID), -1)
        self.assertEqual(auto_counter(player("a", "a", 1, auto_raid=-1, auto_dungeon=3), DUNGEON), 3)
        self.assertIsNone(auto_counter(player("a", "a", 1), RAID))

    def test_what_the_counters_say(self):
        self.assertTrue(auto_joined(-1, None))
        self.assertTrue(auto_joined(-1, -1))
        self.assertTrue(auto_joined(2, None))
        self.assertTrue(auto_joined(2, 3))
        self.assertTrue(auto_joined(0, 1))
        # 0 is off or the last one used; an unchanged count may be an answer from after the join
        self.assertFalse(auto_joined(0, None))
        self.assertFalse(auto_joined(0, 0))
        self.assertFalse(auto_joined(3, 3))
        self.assertFalse(auto_joined(0, 5))
        self.assertFalse(auto_joined(None, None))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Tracking(DBCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.players = []
        self.queries = 0
        self.clock = Clock()
        self.started = True

        async def players():
            self.queries += 1
            return list(self.players)

        async def wait_started(kind):
            return self.started

        # the town's last players answer, read when an event opens
        self.cached = None
        self.tracker = AutoJoinTracker("100", players, wait_started, clock=self.clock, settle=0, town="town",
                                       cached_players=lambda: self.cached)

    async def feed(self, *messages):
        for key, args, char_id in messages:
            self.tracker.on_message(key, args, char_id=char_id)
        await self.tracker.wait()

    async def recorded(self):
        return sorted((r.char_id, r.kind, r.coins) for r in await self.refunds())

    async def test_hand_joins_are_not_refunded(self):
        self.players = [player("a", "aaa", 100, raid=True), player("b", "bbb", 200, raid=True),
                        player("c", "ccc", 300)]
        await self.feed(("raid_start", {}, None), ("join_raid", {}, "a"),
                        ("raid_auto_joined_count", {"playerCount": "1"}, None))
        self.assertEqual(await self.recorded(), [("b", RAID, 600)])

    async def test_every_hand_join_reply_counts(self):
        self.players = [player(c, c, 10, raid=True) for c in "abcd"]
        await self.feed(("raid_start", {}, None), ("raid_scroll_used_joined", {}, "a"),
                        ("join_raid_from_tower", {}, "b"), ("join_raid", {}, "c"),
                        ("auto_raid_joined", {}, "d"))
        self.assertEqual(await self.recorded(), [("d", RAID, 30)])

    async def test_names_announcement_counts_and_ignores_the_names(self):
        self.players = [player("a", "aaa", 100, raid=True), player("b", "bbb", 1000, raid=True)]
        await self.feed(("raid_start", {}, None),
                        ("raid_auto_joined", {"playerNames": "@someone, @else"}, None))
        self.assertEqual(await self.recorded(), [("a", RAID, 300), ("b", RAID, 1500)])

    async def test_one_player_reply(self):
        self.players = [player("a", "aaa", 50, raid=True)]
        await self.feed(("raid_start", {}, None), ("autojoin_raid_joined_counter", {"counter": "3"}, "a"))
        self.assertEqual(await self.recorded(), [("a", RAID, 150)])

    async def test_dungeon_waits_for_the_start_and_reads_indungeon(self):
        self.players = [player("a", "aaa", 100, dungeon=True), player("b", "bbb", 100, raid=True),
                        player("s", "scroller", 100, dungeon=True)]
        await self.feed(("dungeon_scroll_used_joined", {}, "s"), ("dungeon_spawned", {}, None),
                        ("dungeon_auto_joined_count", {"playerCount": "10"}, None))
        self.assertEqual(await self.recorded(), [("a", DUNGEON, 500)])

    async def test_a_dungeon_that_never_starts_records_nothing(self):
        self.started = False
        self.players = [player("a", "aaa", 100, dungeon=True)]
        await self.feed(("dungeon_spawned", {}, None), ("auto_dungeon_joined", {}, "a"))
        self.assertEqual(await self.recorded(), [])

    async def test_more_found_than_announced_records_nothing(self):
        self.players = [player(c, c, 10, raid=True) for c in "abc"]
        with self.assertLogs(autojoinrefund.logger, "WARNING"):
            await self.feed(("raid_start", {}, None), ("raid_auto_joined", {"playerNames": "@a, @b"}, None))
        self.assertEqual(await self.recorded(), [])

    async def test_fewer_found_than_announced_records_those_found(self):
        self.players = [player("a", "aaa", 10, raid=True)]
        await self.feed(("raid_start", {}, None), ("raid_auto_joined", {"playerNames": "@a, @b"}, None))
        self.assertEqual(await self.recorded(), [("a", RAID, 30)])

    async def test_mid_event_start_records_nothing(self):
        self.players = [player("a", "aaa", 10, raid=True)]
        await self.feed(("raid_auto_joined_count", {"playerCount": "1"}, None))
        self.assertEqual((await self.recorded(), self.queries), ([], 0))

    async def test_an_old_start_does_not_count(self):
        self.players = [player("a", "aaa", 10, raid=True)]
        await self.feed(("raid_start", {}, None))
        self.clock.now += autojoinrefund.AUTOJOIN_WINDOW + 1
        await self.feed(("auto_raid_joined", {}, "a"))
        self.assertEqual(await self.recorded(), [])

    async def test_two_announcements_in_one_event_count_each_player_once(self):
        self.players = [player("a", "aaa", 10, raid=True)]
        await self.feed(("raid_start", {}, None), ("auto_raid_joined", {}, "a"))
        self.players.append(player("b", "bbb", 20, raid=True))
        await self.feed(("raid_auto_joined", {"playerNames": "@a, @b"}, None))
        self.assertEqual(await self.recorded(), [("a", RAID, 30), ("b", RAID, 60)])

    async def test_a_new_start_forgets_old_hand_joins(self):
        self.players = [player("a", "aaa", 10, raid=True)]
        await self.feed(("raid_start", {}, None), ("join_raid", {}, "a"))
        self.clock.now += 600
        await self.feed(("raid_start", {}, None), ("auto_raid_joined", {}, "a"))
        self.assertEqual(await self.recorded(), [("a", RAID, 30)])

    async def test_a_scroll_join_just_before_the_start_is_kept(self):
        self.players = [player("a", "aaa", 10, raid=True), player("b", "bbb", 10, raid=True)]
        await self.feed(("raid_scroll_used_joined", {}, "a"))
        self.clock.now += 1
        await self.feed(("raid_start", {}, None), ("auto_raid_joined", {}, "b"))
        self.assertEqual(await self.recorded(), [("b", RAID, 30)])

    async def test_an_auto_use_scroll_start_is_a_hand_join(self):
        # v0.9.8.4a: `!auto use raid scroll 10` joins the reader to the event it starts
        self.players = [player("a", "aaa", 10, raid=True), player("b", "bbb", 10, raid=True),
                        player("s", "sss", 10, dungeon=True), player("d", "ddd", 10, dungeon=True)]
        await self.feed(("auto_use_scroll_used", {"itemName": "Raid Scroll", "used": "1", "total": "10"}, "a"),
                        ("raid_start", {}, None), ("raid_auto_joined_count", {"playerCount": "1"}, None))
        await self.feed(("auto_use_scroll_used", {"itemName": "Dungeon Scroll", "used": "2", "total": "5"}, "s"),
                        ("dungeon_spawned", {}, None), ("dungeon_auto_joined_count", {"playerCount": "1"}, None))
        self.assertEqual(await self.recorded(), [("b", RAID, 30), ("d", DUNGEON, 50)])

    async def test_known_characters_get_their_twitch_id(self):
        await self.character("a", 55)
        self.players = [player("a", "aaa", 10, raid=True), player("b", "bbb", 10, raid=True)]
        await self.feed(("raid_start", {}, None), ("raid_auto_joined", {"playerNames": "@a, @b"}, None))
        self.assertEqual(sorted((r.char_id, r.twitch_id) for r in await self.refunds()),
                         [("a", "55"), ("b", None)])

    async def test_counters_pick_the_auto_joiner_from_unseen_hand_joins(self):
        # before v0.9.8.4a two unseen joiners for an announced one recorded nothing
        self.players = [player("a", "aaa", 10, raid=True, auto_raid=-1),
                        player("b", "bbb", 10, raid=True, auto_raid=0)]
        await self.feed(("raid_start", {}, None), ("raid_auto_joined_count", {"playerCount": "1"}, None))
        self.assertEqual(await self.recorded(), [("a", RAID, 30)])

    async def test_a_last_auto_join_shows_against_the_answer_from_the_start(self):
        self.cached = [player("a", "aaa", 10, auto_raid=1), player("b", "bbb", 10, auto_raid=0)]
        self.players = [player("a", "aaa", 10, raid=True, auto_raid=0),
                        player("b", "bbb", 10, raid=True, auto_raid=0)]
        await self.feed(("raid_start", {}, None), ("auto_raid_joined", {}, "a"))
        self.assertEqual(await self.recorded(), [("a", RAID, 30)])

    async def test_the_answer_from_the_start_is_kept(self):
        self.cached = [player("a", "aaa", 10, auto_dungeon=4)]
        await self.feed(("dungeon_spawned", {}, None))
        self.cached = [player("a", "aaa", 10, auto_dungeon=0)]
        self.players = [player("a", "aaa", 10, dungeon=True, auto_dungeon=3),
                        player("b", "bbb", 10, dungeon=True, auto_dungeon=0),
                        player("c", "ccc", 10, dungeon=True, auto_dungeon=0)]
        await self.feed(("dungeon_auto_joined_count", {"playerCount": "1"}, None))
        self.assertEqual(await self.recorded(), [("a", DUNGEON, 50)])

    async def test_unsure_players_count_when_the_announcement_has_room(self):
        # b used their last auto join, and nothing earlier says so
        self.players = [player("a", "aaa", 10, raid=True, auto_raid=2),
                        player("b", "bbb", 10, raid=True, auto_raid=0)]
        await self.feed(("raid_start", {}, None), ("raid_auto_joined", {"playerNames": "@aaa, @bbb"}, None))
        self.assertEqual(await self.recorded(), [("a", RAID, 30), ("b", RAID, 30)])

    async def test_more_sure_joiners_than_announced_records_nothing(self):
        self.players = [player(c, c, 10, raid=True, auto_raid=-1) for c in "abc"]
        with self.assertLogs(autojoinrefund.logger, "WARNING"):
            await self.feed(("raid_start", {}, None), ("raid_auto_joined", {"playerNames": "@a, @b"}, None))
        self.assertEqual(await self.recorded(), [])

    async def test_a_hand_join_with_auto_on_is_not_refunded(self):
        self.players = [player("a", "aaa", 10, raid=True, auto_raid=-1),
                        player("b", "bbb", 10, raid=True, auto_raid=-1)]
        await self.feed(("raid_start", {}, None), ("join_raid", {}, "a"), ("auto_raid_joined", {}, "b"))
        self.assertEqual(await self.recorded(), [("b", RAID, 30)])

    async def test_a_failed_query_records_nothing(self):
        async def players():
            return None
        self.tracker.players = players
        await self.feed(("raid_start", {}, None), ("auto_raid_joined", {}, "a"))
        self.assertEqual(await self.recorded(), [])


def system(fmt, *args):
    return {
        "Identifier": "message", "Format": fmt, "Args": list(args), "CorrelationId": "",
        "Recipent": {"Platform": "system", "PlatformUserName": "", "PlatformId": "", "CharacterId": ""},
    }


def reply(char_id, user, fmt, *args):
    return {
        "Identifier": "message", "Format": fmt, "Args": list(args), "CorrelationId": "",
        "Recipent": {"Platform": "twitch", "PlatformUserName": user, "PlatformId": "77", "CharacterId": char_id},
    }


class TownWiring(Tracking):
    """Game messages through `RFChannel.process_ravenfall_message` reach the tracker."""

    def make_town(self) -> RFChannel:
        town = RFChannel.__new__(RFChannel)
        town.manager = chat_manager()
        town.channel_name = "town"
        town.channel_id = "100"
        town.rfloc = shared_localization()
        town.named_observes = deque()
        town.island_info_requests = deque()
        town.auto_end_ravebridge = False
        town.ravenfall_loc_strings_path = None
        town.scroll_uses = deque()
        town.autojoin_done_at = {}
        town.record_character = mock.AsyncMock()
        town.process_auto_raid_sessionless = mock.AsyncMock()
        town.get_player = mock.AsyncMock(return_value=None)
        town.loot = None
        town.chat_bursts = mock.Mock()
        town.chat_bursts.group_for.return_value = None
        town.autojoin = self.tracker
        return town

    async def test_messages_reach_the_tracker(self):
        town = self.make_town()
        self.players = [player("a", "aaa", 100, raid=True), player("b", "bbb", 100, raid=True),
                        player("c", "ccc", 100, raid=True)]
        for m in (system("A level {raidLevel} raid boss has appeared! Help fight him by typing !raid", "100"),
                  reply("a", "aaa", "You have joined the raid. Good luck!"),
                  system("{playerNames} have automatically joined the raid!", "@bbb, @ccc")):
            await town.process_ravenfall_message(m, None)
        await self.tracker.wait()
        self.assertEqual(await self.recorded(), [("b", RAID, 300), ("c", RAID, 300)])

    async def test_auto_use_scroll_replies_reach_the_tracker(self):
        town = self.make_town()
        self.players = [player("a", "aaa", 100, raid=True), player("b", "bbb", 100, raid=True)]
        for m in (reply("a", "aaa", "Auto use: {itemName} {used} of {total} used.", "Raid Scroll", 1, 10),
                  system("A level {raidLevel} raid boss has appeared! Help fight him by typing !raid", "100"),
                  system("{playerCount} players have automatically joined the raid!", "1")):
            await town.process_ravenfall_message(m, None)
        await self.tracker.wait()
        self.assertEqual(await self.recorded(), [("b", RAID, 300)])
        self.assertEqual(len(town.scroll_uses), 1)

    async def test_towns_without_refunds_ignore_them(self):
        town = self.make_town()
        town.autojoin = None
        self.players = [player("a", "aaa", 100, raid=True)]
        for m in (system("A level {raidLevel} raid boss has appeared! Help fight him by typing !raid", "100"),
                  reply("a", "aaa", "You have automatically joined the raid!")):
            await town.process_ravenfall_message(m, None)
        self.assertEqual(self.queries, 0)


# --- [ claiming ] -------------------------------------------------------------

class Sender:
    def __init__(self, error=None):
        self.sent = []
        self.error = error

    async def __call__(self, coins):
        self.sent.append(coins)
        if self.error is not None:
            raise self.error


class Claims(DBCase):
    def at(self, delta=timedelta()):
        return lambda: NOW + delta

    async def test_full_claim(self):
        await self.add_refund(1_000, ago=timedelta(hours=3), kind=RAID)
        await self.add_refund(2_500, ago=timedelta(hours=2), kind=DUNGEON)
        send = Sender()
        result = await claim("1", "100", send, now=self.at())
        self.assertEqual((send.sent, result.sent, result.raids, result.dungeons), ([3_500], 3_500, 1, 1))
        self.assertEqual(sent_text(result), "Sent 3,500 coins for 1 raid and 1 dungeon.")
        self.assertTrue(all(r.claim_id == result.claim_id for r in await self.refunds()))
        self.assertEqual([(c.coins, c.channel_id) for c in await self.claims()], [(3_500, "100")])

    async def test_refunds_from_every_town_pool(self):
        await self.add_refund(1_000, channel="100")
        await self.add_refund(1_500, channel="200")
        result = await claim("1", "200", Sender(), now=self.at())
        self.assertEqual(result.sent, 2_500)

    async def test_nothing_to_claim(self):
        await self.add_refund(1_000, twitch_id="2")
        with self.assertRaises(NothingToClaim):
            await claim("1", "100", Sender(), now=self.at())

    async def test_character_only_rows_are_resolved_at_claim(self):
        await self.character("c9", 1)
        await self.add_refund(700, twitch_id=None, char_id="c9")
        await self.add_refund(800, twitch_id=None, char_id="other")
        result = await claim("1", "100", Sender(), now=self.at())
        self.assertEqual(result.sent, 700)
        rows = {r.char_id: r for r in await self.refunds()}
        self.assertEqual((rows["c9"].twitch_id, rows["other"].twitch_id), ("1", None))
        self.assertIsNone(rows["other"].claim_id)

    async def test_failed_send_marks_nothing(self):
        await self.add_refund(1_000)
        with self.assertRaises(CouldNotSendItemsError):
            await claim("1", "100", Sender(CouldNotSendItemsError("no")), now=self.at())
        self.assertEqual(await self.claims(), [])
        self.assertIsNone((await self.refunds())[0].claim_id)

    async def test_partial_send_marks_what_was_covered(self):
        await self.add_refund(1_000, ago=timedelta(hours=3))
        await self.add_refund(1_000, ago=timedelta(hours=2))
        await self.add_refund(1_000, ago=timedelta(hours=1))
        with self.assertRaises(PartialSendError):
            await claim("1", "100", Sender(PartialSendError("ran out", 1_500)), now=self.at())
        self.assertEqual([r.claim_id is not None for r in await self.refunds()], [True, False, False])
        self.assertEqual([c.coins for c in await self.claims()], [1_500])

    async def test_over_the_limit_pays_up_to_it_oldest_first(self):
        # 25,000 rows of 2,500: 62.5M, more than one window's 50M
        async with AsyncSession(self.engine) as session:
            await session.execute(insert(AutoJoinRefund), [
                dict(twitch_id="1", char_id="c1", channel_id="100", kind=DUNGEON, coins=2_500,
                     timestamp=NOW - timedelta(hours=1, seconds=i))
                for i in range(25_000)
            ])
            await session.commit()
        send = Sender()
        result = await claim("1", "100", send, now=self.at())
        self.assertEqual(send.sent, [CLAIM_LIMIT])
        rows = await self.refunds()
        claimed = [r for r in rows if r.claim_id is not None]
        self.assertEqual(len(claimed), 20_000)
        newest_claimed = max(r.timestamp for r in claimed)
        oldest_left = min(r.timestamp for r in rows if r.claim_id is None)
        self.assertLess(newest_claimed, oldest_left)
        # 12.5M left; the 50M paid now turns 12 hours old at 00:00
        self.assertEqual(
            sent_text(result),
            "Sent 50,000,000 coins for 20,000 dungeons. "
            "You can claim 12,500,000 more (5,000 dungeons) after 00:00 UTC.",
        )

    async def test_reply_names_the_time_the_window_allows_the_rest(self):
        await self.add_claim(30_000_000, ago=timedelta(hours=9, minutes=29, seconds=30))  # 02:30:30
        await self.add_claim(10_000_000, ago=timedelta(hours=2))                         # 10:00
        await self.add_refund(2_500, ago=timedelta(minutes=30), kind=DUNGEON)
        for _ in range(5):
            await self.add_refund(2_000_000, ago=timedelta(minutes=20), kind=RAID)
        result = await claim("1", "100", Sender(), now=self.at())
        # 40M paid in the window: 10M of room takes the 2,500 and four 2M rows (8,002,500)
        self.assertEqual(result.sent, 8_002_500)
        # 2M left: needs 30M's claim to age out at 14:30:30, rounded up to 14:31
        self.assertEqual(
            sent_text(result),
            "Sent 8,002,500 coins for 4 raids and 1 dungeon. You can claim 2,000,000 more (1 raid) after 14:31 UTC.",
        )

    async def test_limit_used_up(self):
        await self.add_claim(CLAIM_LIMIT, ago=timedelta(hours=3))
        await self.add_refund(1_000)
        with self.assertRaises(LimitReached) as caught:
            await claim("1", "100", Sender(), now=self.at())
        b = caught.exception.balance
        self.assertEqual((b.claimable, b.next_amount, b.after), (0, 1_000, NOW + timedelta(hours=9)))
        self.assertEqual(
            limit_text(b),
            "You've reached the 12-hour claim limit (50,000,000 coins). "
            "You can claim 1,000 more (1 raid) after 21:00 UTC.",
        )

    async def test_a_claim_after_the_window_is_allowed(self):
        await self.add_claim(CLAIM_LIMIT, ago=timedelta(hours=12, seconds=1))
        await self.add_refund(1_000)
        result = await claim("1", "100", Sender(), now=self.at())
        self.assertEqual(result.sent, 1_000)

    async def test_a_claim_inside_the_window_gets_the_room_left(self):
        await self.add_claim(CLAIM_LIMIT - 2_000, ago=timedelta(hours=11))
        await self.add_refund(1_500, ago=timedelta(hours=3))
        await self.add_refund(1_000, ago=timedelta(hours=2), kind=DUNGEON)
        await self.add_refund(100, ago=timedelta(hours=1))
        result = await claim("1", "100", Sender(), now=self.at())
        # 2,000 of room: the 1,500 fits, the next 1,000 doesn't, so stop (no skipping ahead to the 100)
        self.assertEqual(result.sent, 1_500)
        self.assertEqual(
            sent_text(result),
            "Sent 1,500 coins for 1 raid. You can claim 1,100 more (1 raid and 1 dungeon) after 13:00 UTC.",
        )

    async def test_other_players_claims_do_not_count(self):
        await self.add_claim(CLAIM_LIMIT, twitch_id="2")
        await self.add_refund(1_000)
        self.assertEqual((await claim("1", "100", Sender(), now=self.at())).sent, 1_000)

    async def test_town_daily_limit(self):
        await self.add_claim(9_000, twitch_id="2", ago=timedelta(hours=5))
        await self.add_refund(1_000, ago=timedelta(hours=2), kind=RAID)
        await self.add_refund(1_000, ago=timedelta(hours=1), kind=DUNGEON)
        result = await claim("1", "100", Sender(), town_daily_limit=10_000, now=self.at())
        self.assertEqual(result.sent, 1_000)
        self.assertEqual(sent_text(result), "Sent 1,000 coins for 1 raid. You can claim 1,000 more (1 dungeon).")
        with self.assertRaises(TownLimitReached):
            await claim("1", "100", Sender(), town_daily_limit=10_000, now=self.at())
        # off by default, and other towns pay
        self.assertEqual((await claim("1", "200", Sender(), now=self.at())).sent, 1_000)

    async def test_balance(self):
        await self.add_claim(CLAIM_LIMIT - 1_000, ago=timedelta(hours=4))
        await self.add_refund(800, ago=timedelta(hours=2), kind=RAID)
        await self.add_refund(800, ago=timedelta(hours=1), kind=DUNGEON)
        b = await balance("1", now=NOW)
        self.assertEqual((b.unclaimed, b.claimable, b.raids, b.dungeons), (1_600, 800, 1, 1))
        self.assertEqual(
            balance_text(b),
            "You have 1,600 coins in auto-join refunds for 1 raid and 1 dungeon "
            "(800 claimable now, or 1,600 after 20:00 UTC).",
        )
        await self.add_refund(1_200, twitch_id="2", ago=timedelta(hours=1), kind=RAID)
        self.assertEqual(
            balance_text(await balance("2", now=NOW)),
            "You have 1,200 coins in auto-join refunds for 1 raid, ready to claim.",
        )
        await self.add_claim(CLAIM_LIMIT, twitch_id="3", ago=timedelta(hours=2))
        await self.add_refund(2_000, twitch_id="3", ago=timedelta(hours=1), kind=DUNGEON)
        self.assertEqual(
            balance_text(await balance("3", now=NOW)),
            "You have 2,000 coins in auto-join refunds for 1 dungeon "
            "(12-hour limit reached — you can claim 2,000 after 22:00 UTC).",
        )
        self.assertEqual(balance_text(await balance("9", now=NOW)), "You have no auto-join refunds to claim.")

    async def test_total_balance(self):
        self.assertEqual(await total_balance(), TotalBalance(0, 0, 0, 0, 0))
        self.assertEqual(total_balance_text(await total_balance()), "There are no unclaimed auto-join refunds.")

        # Claimed and zero-coin rows do not count toward the unclaimed total
        await self.add_refund(5_000, twitch_id="1", char_id="c1", claim_id=1, kind=DUNGEON)
        await self.add_refund(0, twitch_id="2", char_id="c2", kind=RAID)
        self.assertEqual(await total_balance(), TotalBalance(0, 0, 0, 0, 0))

        # Single user across two towns + an unresolved row for their linked character
        await self.character("c1_alt", 1)
        await self.add_refund(1_000, twitch_id="1", char_id="c1", channel="100", kind=RAID)
        await self.add_refund(1_500, twitch_id="1", char_id="c1", channel="200", kind=RAID)
        await self.add_refund(500, twitch_id=None, char_id="c1_alt", channel="100", kind=DUNGEON)
        single = await total_balance()
        self.assertEqual(single, TotalBalance(3_000, 1, 3, 2, 1))
        self.assertEqual(
            total_balance_text(single),
            "Total unclaimed auto-join refunds: 3,000 coins for 2 raids and 1 dungeon across 1 user.",
        )

        # Second known user and an unresolved unknown character both add distinct players
        await self.add_refund(2_500, twitch_id="2", char_id="c2", channel="100", kind=DUNGEON)
        await self.add_refund(750, twitch_id=None, char_id="unknown_char", channel="200", kind=RAID)
        combined = await total_balance()
        self.assertEqual(combined, TotalBalance(6_250, 3, 5, 3, 2))
        self.assertEqual(
            total_balance_text(combined),
            "Total unclaimed auto-join refunds: 6,250 coins for 3 raids and 2 dungeons across 3 users.",
        )

        # Excluded characters (multichat's) are left out
        self.assertEqual(
            await total_balance(exclude_char_ids={"c1", "unknown_char"}),
            TotalBalance(3_000, 2, 2, 0, 2),
        )

    async def test_purge_keeps_unclaimed(self):
        await self.add_refund(1, ago=timedelta(days=31), claim_id=1)
        await self.add_refund(2, ago=timedelta(days=31))
        await self.add_refund(3, ago=timedelta(days=1), claim_id=1)
        await self.add_claim(5, ago=timedelta(days=31))
        self.assertEqual(await purge_old_refunds(now=NOW), 1)
        self.assertEqual(sorted(r.coins for r in await self.refunds()), [2, 3])
        self.assertEqual(await self.claims(), [])


class AfterTimes(unittest.TestCase):
    def test_fits_now(self):
        self.assertIsNone(available_after([(NOW, 10)], 100, NOW, limit=200))

    def test_oldest_claims_free_room_first(self):
        claims = [(NOW - timedelta(hours=10), 60), (NOW - timedelta(hours=5), 60)]
        self.assertEqual(available_after(claims, 50, NOW, limit=120), NOW + timedelta(hours=2))
        self.assertEqual(available_after(claims, 100, NOW, limit=120), NOW + timedelta(hours=7))

    def test_rounds_up_to_the_minute(self):
        claims = [(NOW - timedelta(hours=1, seconds=1), 100)]
        self.assertEqual(available_after(claims, 50, NOW, limit=100), NOW + timedelta(hours=11, minutes=0))
        claims = [(NOW - timedelta(hours=1, seconds=-1), 100)]
        self.assertEqual(available_after(claims, 50, NOW, limit=100), NOW + timedelta(hours=11, minutes=1))


class ReplyFormatting(unittest.TestCase):
    """Formatting of raid and dungeon counts in autorefund chat replies."""

    def test_format_event_counts(self) -> None:
        self.assertEqual(format_event_counts(0, 0), "")
        self.assertEqual(format_event_counts(1, 0), "1 raid")
        self.assertEqual(format_event_counts(3, 0), "3 raids")
        self.assertEqual(format_event_counts(0, 1), "1 dungeon")
        self.assertEqual(format_event_counts(0, 1_200), "1,200 dungeons")
        self.assertEqual(format_event_counts(1, 1), "1 raid and 1 dungeon")
        self.assertEqual(format_event_counts(2, 1), "2 raids and 1 dungeon")
        self.assertEqual(format_event_counts(1, 4), "1 raid and 4 dungeons")

    def test_remaining_over_claim_limit_separates_next_cap_from_total_events(self) -> None:
        remaining = Balance(
            unclaimed=62_500_000,
            claimable=0,
            paid_in_window=CLAIM_LIMIT,
            after=NOW + timedelta(hours=12),
            next_amount=CLAIM_LIMIT,
            raids=0,
            dungeons=25_000,
        )
        result = ClaimResult(sent=CLAIM_LIMIT, balance=remaining, claim_id=1, raids=0, dungeons=20_000)
        self.assertEqual(
            sent_text(result),
            "Sent 50,000,000 coins for 20,000 dungeons. "
            "You can claim 50,000,000 more after 00:00 UTC (62,500,000 coins left for 25,000 dungeons).",
        )
        self.assertEqual(
            limit_text(remaining),
            "You've reached the 12-hour claim limit (50,000,000 coins). "
            "You can claim 50,000,000 more after 00:00 UTC (62,500,000 coins left for 25,000 dungeons).",
        )

    def test_balance_text_town_limited(self) -> None:
        town_capped = Balance(
            unclaimed=4_000,
            claimable=0,
            paid_in_window=0,
            after=None,
            next_amount=4_000,
            town_limited=True,
            raids=1,
            dungeons=1,
        )
        self.assertEqual(
            balance_text(town_capped),
            "You have 4,000 coins in auto-join refunds for 1 raid and 1 dungeon, "
            "but this town has reached its daily payout limit.",
        )
        partial_town_capped = Balance(
            unclaimed=4_000,
            claimable=1_500,
            paid_in_window=0,
            after=None,
            next_amount=4_000,
            town_limited=True,
            raids=1,
            dungeons=1,
        )
        self.assertEqual(
            balance_text(partial_town_capped),
            "You have 4,000 coins in auto-join refunds for 1 raid and 1 dungeon "
            "(1,500 claimable now; this town has reached its daily payout limit).",
        )


# --- [ the cog ] --------------------------------------------------------------

class Cog(DBCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.town = SimpleNamespace(
            channel_id="100", channel_name="town", autojoin_refunds=True, autojoin_refund_daily_limit=0,
            get_player=mock.AsyncMock(return_value={"name": "alice"}),
        )
        manager = SimpleNamespace(get_channel=lambda channel_id=None, channel_name=None: self.town)
        self.cog = AutoJoinRefundCog.__new__(AutoJoinRefundCog)
        self.cog.global_context = SimpleNamespace(ravenfall_manager=manager)
        self.send_coins = mock.AsyncMock()
        self.patch_send = mock.patch.object(cog_module, "send_coins", self.send_coins)
        self.patch_send.start()
        self.patch_now = mock.patch.object(autojoinrefund, "utcnow", lambda: NOW)
        self.patch_now.start()

    async def asyncTearDown(self):
        self.patch_send.stop()
        self.patch_now.stop()
        await super().asyncTearDown()

    def redeem(self):
        ctx = mock.Mock()
        ctx.data = SimpleNamespace(broadcaster_user_id="100", user_id="1", user_login="alice")
        ctx.cancel = mock.AsyncMock()
        ctx.fulfill = mock.AsyncMock()
        ctx.send = mock.AsyncMock()
        return ctx

    async def run_redeem(self):
        ctx = self.redeem()
        with mock.patch.object(cog_module.asyncio, "sleep", mock.AsyncMock()):
            await self.cog.claim_redeem(ctx)
        return ctx

    async def test_redeem_pays_and_fulfills(self):
        await self.add_refund(1_200)
        ctx = await self.run_redeem()
        self.send_coins.assert_awaited_once()
        self.assertEqual(self.send_coins.await_args.args[:3], ("alice", self.town, 1_200))
        ctx.fulfill.assert_awaited_once()
        ctx.cancel.assert_not_awaited()
        ctx.send.assert_awaited_with("@alice Sent 1,200 coins for 1 raid.")

    async def test_redeem_with_nothing_cancels(self):
        ctx = await self.run_redeem()
        ctx.cancel.assert_awaited_once()
        ctx.send.assert_awaited_with("@alice You have no auto-join refunds to claim. Your points were refunded.")

    async def test_redeem_not_in_game_cancels(self):
        await self.add_refund(1_200)
        self.town.get_player.return_value = {}
        ctx = await self.run_redeem()
        ctx.cancel.assert_awaited_once()
        self.send_coins.assert_not_awaited()

    async def test_redeem_short_stock_cancels(self):
        await self.add_refund(1_200)
        self.send_coins.side_effect = OutOfItemsError("Not enough stock")
        ctx = await self.run_redeem()
        ctx.cancel.assert_awaited_once()
        self.assertIsNone((await self.refunds())[0].claim_id)

    async def test_redeem_recipient_gone_cancels(self):
        await self.add_refund(1_200)
        self.send_coins.side_effect = RecipientNotFoundError("gone")
        ctx = await self.run_redeem()
        ctx.cancel.assert_awaited_once()

    async def test_redeem_partial_fulfills(self):
        await self.add_refund(1_000, ago=timedelta(hours=2))
        await self.add_refund(1_000, ago=timedelta(hours=1))
        self.send_coins.side_effect = PartialSendError("ran out", 1_000)
        ctx = await self.run_redeem()
        ctx.fulfill.assert_awaited_once()
        self.assertEqual([r.claim_id is not None for r in await self.refunds()], [True, False])

    async def test_redeem_over_the_limit_cancels(self):
        await self.add_claim(CLAIM_LIMIT, ago=timedelta(hours=1))
        await self.add_refund(1_000)
        ctx = await self.run_redeem()
        ctx.cancel.assert_awaited_once()
        self.send_coins.assert_not_awaited()
        self.assertIn("after 23:00 UTC", ctx.send.await_args.args[0])

    async def test_redeem_in_a_town_without_refunds_cancels(self):
        self.town.autojoin_refunds = False
        await self.add_refund(1_000)
        ctx = await self.run_redeem()
        ctx.cancel.assert_awaited_once()
        self.send_coins.assert_not_awaited()


class TotalCommand(DBCase):
    """`!autorefund total` and its aliases: mod/admin-only combined balance command."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.g_ctx = GlobalContext()
        self.event_manager = EventManager(self.g_ctx)
        self.dispatcher = CommandDispatcher()
        self.event_manager.add_dispatcher(self.dispatcher)
        self.event_manager.add_dispatcher(TwitchRedeemDispatcher())
        async def noop_setup(_self) -> None:
            return None

        with mock.patch.object(AutoJoinRefundCog, "setup", noop_setup):
            await self.event_manager.add_cog(AutoJoinRefundCog)
        self.char_info = {"status": 200, "data": []}
        patcher = mock.patch.object(cog_module, "get_char_info", mock.AsyncMock(side_effect=lambda: self.char_info))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def dispatch(self, text: str, *, roles: set[UserRole], author_id: str = "1"):
        msg = MessageEvent(
            data={},
            text=text,
            id="msg-1",
            author_login="tester",
            author_name="tester",
            author_id=author_id,
            author_roles=roles,
            room_name="town",
            room_id="100",
            room_capabilities=None,
            bot_user_login="bot",
            bot_user_name="bot",
            bot_user_id="b1",
            platform=EventSource.Twitch,
        )
        reply_mock = mock.AsyncMock()
        msg.reply = reply_mock  # type: ignore[method-assign]
        result = await self.dispatcher.dispatch(self.g_ctx, msg, respond_to_errors=False)
        return result, reply_mock

    async def test_regular_user_is_denied(self) -> None:
        await self.add_refund(1_500, twitch_id="1", char_id="c1")
        with self.assertRaises(CheckFailure):
            __ = await self.dispatch("!autorefund total", roles={UserRole.USER})

    async def test_moderator_and_admins_are_allowed(self) -> None:
        await self.add_refund(1_500, twitch_id="1", char_id="c1", kind=RAID)
        await self.add_refund(2_500, twitch_id="2", char_id="c2", kind=DUNGEON)
        for idx, role in enumerate((UserRole.MODERATOR, UserRole.ADMINISTRATOR, UserRole.BOT_ADMINISTRATOR), start=1):
            result, reply_mock = await self.dispatch(
                "!autorefund total", roles={role}, author_id=str(100 + idx)
            )
            self.assertIsNone(result.error)
            reply_mock.assert_awaited_once_with(
                "Total unclaimed auto-join refunds: 4,000 coins for 1 raid and 1 dungeon across 2 users."
            )

    async def test_aliases_dispatch_to_total(self) -> None:
        await self.add_refund(1_200, twitch_id="1", char_id="c1", kind=RAID)
        aliases = (
            "!autojoinrefund total",
            "!autorefund balance all",
            "!autojoinrefund balance all",
            "!autorefund bal all",
            "!autorefund all",
            "!autojoinrefund all",
        )
        for idx, text in enumerate(aliases, start=1):
            result, reply_mock = await self.dispatch(
                text, roles={UserRole.MODERATOR}, author_id=str(200 + idx)
            )
            self.assertIsNone(result.error, msg=f"Failed for {text}")
            reply_mock.assert_awaited_once_with(
                "Total unclaimed auto-join refunds: 1,200 coins for 1 raid across 1 user."
            )

    async def test_multichat_characters_are_left_out_unless_all(self) -> None:
        await self.add_refund(1_500, twitch_id="1", char_id="c1", kind=RAID)
        await self.add_refund(2_500, twitch_id="2", char_id="mc1", kind=DUNGEON)
        self.char_info = {"status": 200, "data": [{"id": "mc1", "user_name": "streamer", "index": 1}]}
        __, reply_mock = await self.dispatch("!autorefund total", roles={UserRole.MODERATOR}, author_id="300")
        reply_mock.assert_awaited_once_with(
            "Total unclaimed auto-join refunds: 1,500 coins for 1 raid across 1 user."
        )
        for idx, flag in enumerate(("-a", "--all"), start=1):
            __, reply_mock = await self.dispatch(
                f"!autorefund total {flag}", roles={UserRole.MODERATOR}, author_id=str(300 + idx)
            )
            reply_mock.assert_awaited_once_with(
                "Total unclaimed auto-join refunds: 4,000 coins for 1 raid and 1 dungeon across 2 users."
            )

    async def test_multichat_down_asks_for_all(self) -> None:
        await self.add_refund(1_500, twitch_id="1", char_id="c1", kind=RAID)
        self.char_info = {"status": 500, "error": "Failed to fetch"}
        __, reply_mock = await self.dispatch("!autorefund total", roles={UserRole.MODERATOR}, author_id="400")
        reply_mock.assert_awaited_once_with("Couldn't get multichat's characters. Use -a to count every character.")


if __name__ == "__main__":
    unittest.main()
