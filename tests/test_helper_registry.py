"""The helper registry (bot/helpers/): accounts, towns, stock, uses, desync, the import,
the comparison with multichat and the `!helper` commands."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

import ravenpy
from bot.cogs import helpers as cog_module
from bot.cogs.helpers import HelpersCog, build_list
from bot.commands.enums import UserRole
from bot.config import Settings
from bot.helpers import refresh
from bot.helpers.compare import MultichatComparison, compare_characters
from bot.helpers.refresh import (
    AccountRead,
    HelperRefresher,
    character_desync_s,
    desync_error_s,
    read_account,
    to_helper_character,
    town_desyncs,
    trimmed_mean,
)
from bot.helpers.registry import (
    MISSING_READS,
    HelperAccount,
    HelperCharacter,
    HelperItem,
    HelperRegistry,
    StockUnknown,
)
from bot.ravenfallmanager import RFChannelManager
from database import models
from scripts import import_helpers
from tests.async_case import AsyncTestCase
from tests.helper_case import HelperCogCase
from tests.test_channel_bugfixes import set_env
from tests.test_helper_characters import _payload, make_item

ADMIN = {UserRole.ADMINISTRATOR, UserRole.USER}
NOW = 1_800_000_000.0
SCROLL = "raid-scroll-id"


def helper(char_id="c1", twitch_id="10", login="alice", index=1, *, scrolls=5, coins=100, **fields) -> HelperCharacter:
    fields.setdefault("read_at", NOW)
    items = (HelperItem(SCROLL, "Raid Scroll", scrolls),) if scrolls else ()
    return HelperCharacter(
        char_id=char_id, twitch_id=twitch_id, login=login, index=index, items=items, coins=coins, **fields,
    )


def raven_char(name="Main", index=0, user="Alice", user_id="10", **kwargs) -> ravenpy.Character:
    return ravenpy.Character(_payload(name=name, index=index, user=user, user_id=user_id, **kwargs))


class FakeRavenNest:
    """`get_character` answering from `{(twitch id, number): a character or an exception}`."""

    def __init__(self, characters=None):
        self._auth = "token"
        self.characters = characters or {}
        self.calls: list[tuple[str, str]] = []
        self.logins = 0

    async def login(self):
        self.logins += 1

    async def get_character(self, twitch_id, number=1):
        self.calls.append((twitch_id, number))
        answer = self.characters.get((twitch_id, str(number)))
        if isinstance(answer, BaseException):
            raise answer
        return answer


class RegistryCase(AsyncTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.run_sync(models.Base.metadata.create_all)

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(self.engine) as session:
                yield session
                await session.commit()

        self.session = session_factory
        self.registry = await self.loaded()

    async def loaded(self) -> HelperRegistry:
        """The registry as the next start of the bot would load it."""
        registry = HelperRegistry(self.session, clock=lambda: NOW)
        await registry.load()
        return registry

    async def add(self, *characters: HelperCharacter, login="alice", twitch_id="10"):
        await self.registry.add_account(
            HelperAccount(twitch_id, login), characters, mark=self.registry.mark(), added_by="mod",
        )

    def read(self, *characters, mark=None, complete=True, twitch_id="10"):
        self.registry.apply_read(
            twitch_id, characters, mark=self.registry.mark() if mark is None else mark, complete=complete,
        )

    def char(self, char_id="c1") -> HelperCharacter:
        return next(c for c in self.registry.characters() if c.char_id == char_id)


class Accounts(RegistryCase):
    async def test_survive_a_restart_without_their_stock(self):
        await self.add(helper(), helper("c2", index=2))
        self.registry.place({"town": {"c1"}})
        await self.registry.save()
        after = await self.loaded()
        self.assertEqual(after.accounts(), [HelperAccount("10", "alice")])
        first, second = after.characters()
        self.assertEqual((first.town_id, first.read_at), ("town", None))
        self.assertIsNotNone(first.town_seen_at)
        self.assertIsNone(second.town_id)

    async def test_found_by_login_or_id(self):
        await self.add(helper())
        self.assertEqual(self.registry.account("ALICE"), self.registry.account("10"))
        self.assertIsNone(self.registry.account("bob"))

    async def test_remove_forgets_the_characters_too(self):
        await self.add(helper())
        self.assertEqual((await self.registry.remove_account("10")).login, "alice")
        self.assertIsNone(await self.registry.remove_account("10"))
        self.assertEqual(self.registry.characters(), [])
        self.assertEqual((await self.loaded()).accounts(), [])
        async with self.session() as session:
            self.assertEqual(list(await session.execute(select(models.HelperCharacter))), [])

    async def test_a_read_from_before_the_removal_does_not_bring_it_back(self):
        await self.add(helper())
        self.registry.place({"town": {"c1"}})  # leaves something to save
        await self.registry.remove_account("10")
        self.read(helper())
        await self.registry.save()
        self.assertEqual(self.registry.characters(), [])
        self.assertEqual((await self.loaded()).characters(), [])

    async def test_a_renamed_account_keeps_its_place(self):
        await self.add(helper(), helper("c2", index=2))
        self.read(helper(login="alicia"), complete=False)
        await self.registry.save()
        self.assertEqual([c.login for c in self.registry.characters()], ["alicia", "alicia"])
        self.assertEqual((await self.loaded()).accounts()[0].login, "alicia")

    async def test_a_failed_save_is_tried_again(self):
        await self.add(helper())
        await self.registry.save()
        self.registry.place({"town": {"c1"}})
        with mock.patch.object(self.registry, "_session", side_effect=OSError("locked")):
            with self.assertRaises(OSError):
                await self.registry.save()
        await self.registry.save()
        self.assertEqual((await self.loaded()).characters()[0].town_id, "town")

    async def test_a_stored_character_goes_after_several_full_reads(self):
        await self.add(helper(), helper("c2", index=2))
        for _ in range(MISSING_READS - 1):
            self.read(helper())
        self.read(helper(), complete=False)  # a read with an error says nothing
        self.read(complete=True)  # neither does one without any characters
        self.assertEqual(len(self.registry.characters()), 2)
        self.read(helper())
        self.assertEqual([c.char_id for c in self.registry.characters()], ["c1"])
        await self.registry.save()
        self.assertEqual(len((await self.loaded()).characters()), 1)


class Towns(RegistryCase):
    async def test_a_character_no_game_shows_keeps_its_town(self):
        await self.add(helper())
        self.registry.place({"a": {"c1"}, "b": set()})
        self.assertEqual((self.char().town_id, self.char().in_game), ("a", True))
        self.registry.place({"a": set(), "b": set()})  # a restarted game with nobody in it yet
        self.assertEqual((self.char().town_id, self.char().in_game), ("a", False))
        self.registry.place({"a": None, "b": set()})  # a game that doesn't answer
        self.assertEqual((self.char().town_id, self.char().in_game), ("a", None))

    async def test_a_move(self):
        await self.add(helper())
        self.registry.place({"a": {"c1"}, "b": set()})
        self.registry.place({"a": {"c1"}, "b": {"c1"}})  # a's answer is an old one
        self.assertEqual(self.char().town_id, "a")
        self.registry.place({"a": set(), "b": {"c1"}})
        self.assertEqual(self.char().town_id, "b")

    async def test_a_read_keeps_the_town(self):
        await self.add(helper())
        self.registry.place({"a": {"c1"}})
        self.read(helper(town_id="elsewhere"))
        self.assertEqual((self.char().town_id, self.char().in_game), ("a", True))

    async def test_places_from_the_players_rows(self):
        await self.add(helper(), helper("c2", index=2))
        towns = {"a": [{"id": "C1", "name": "alice"}, {"name": "no id"}], "b": None, "c": OSError("x")}
        asked = []

        def channel(name, answer):
            async def get_players(**freshness):
                asked.append(freshness)
                if isinstance(answer, Exception):
                    raise answer
                return answer
            return SimpleNamespace(channel_id=name, channel_name=name, get_players=get_players)

        manager = SimpleNamespace(channels=[channel(n, a) for n, a in towns.items()])
        with self.assertLogs("bot.helpers.refresh", "WARNING"):
            await HelperRefresher(manager, self.registry).place_characters()
        self.assertEqual((self.char("c1").town_id, self.char("c1").in_game), ("a", True))
        self.assertEqual((self.char("c2").town_id, self.char("c2").in_game), (None, None))
        self.assertTrue(all(f["max_age"] >= 60 and "fresh" not in f for f in asked))


class Stock(RegistryCase):
    async def test_unknown_is_an_error_and_never_zero(self):
        with self.assertRaises(StockUnknown):
            HelperRegistry(self.session).town_stock("a")  # not loaded
        with self.assertRaises(StockUnknown):
            self.registry.town_stock("a")  # no accounts
        await self.add(helper())
        self.registry.place({"a": {"c1"}})
        with self.assertRaises(StockUnknown):
            self.registry.town_stock("a")  # not everyone has been read
        self.registry.finish_round()
        self.assertEqual(self.registry.town_stock("a").scrolls["Raid Scroll"], 5)

        await self.registry.save()
        self.registry = await self.loaded()
        self.registry.finish_round()
        with self.assertRaises(StockUnknown):
            self.registry.town_stock("a")  # RavenNest said nothing about the ones there
        self.assertEqual(self.registry.town_stock("b").items, {})

    async def test_adds_up_a_town(self):
        await self.add(helper(), helper("c2", index=2, scrolls=2))
        await self.add(
            helper("c3", "11", "bob", coins=7, read_at=NOW - 50), helper("c4", "11", "bob", 2, read_at=None),
            login="bob", twitch_id="11",
        )
        self.registry.place({"a": {"c1", "c2", "c3", "c4"}})
        self.registry.finish_round()
        stock = self.registry.town_stock("a")
        self.assertEqual(stock.items, {SCROLL: 12})
        self.assertEqual(stock.coins, 107)  # alice's coins are the same for both characters
        self.assertEqual(stock.oldest_read_at, NOW - 50)
        self.assertEqual(stock.unread, ("bob #2",))

    async def test_uses_come_off_at_once(self):
        two_stacks = replace(helper(), items=(
            HelperItem(SCROLL, "Raid Scroll", 3, soulbound=True), HelperItem(SCROLL, "Raid Scroll", 3),
        ))
        await self.add(two_stacks, helper("c2", index=2))
        self.assertTrue(self.registry.track_item_use("c1", SCROLL, 4))
        self.assertEqual([i.amount for i in self.char().items], [2])
        self.assertTrue(self.registry.track_item_use("c1", SCROLL, 99))
        self.assertEqual(self.char().items, ())
        self.assertFalse(self.registry.track_item_use("c1", SCROLL, 1))
        self.assertTrue(self.registry.track_coin_use("10", 30))
        self.assertEqual([c.coins for c in self.registry.characters()], [70, 70])
        self.registry.track_coin_use("10", 1000)
        self.assertEqual(self.char("c2").coins, 0)
        self.assertFalse(self.registry.track_coin_use("99", 1))

    async def test_a_read_from_before_a_use_does_not_undo_it(self):
        await self.add(helper(scrolls=5, coins=100))
        mark = self.registry.mark()
        self.registry.track_item_use("c1", SCROLL, 2)
        self.registry.track_coin_use("10", 60)
        ore = HelperItem("ore", "Iron Ore", 9)
        old_read = helper(scrolls=5, coins=100, training="Mining")
        self.read(replace(old_read, items=old_read.items + (ore,)), mark=mark)
        char = self.char()
        self.assertEqual({i.item_id: i.amount for i in char.items}, {SCROLL: 3, "ore": 9})
        self.assertEqual((char.coins, char.training), (40, "Mining"))
        self.read(helper(scrolls=4, coins=55))  # began after the use, so it's right
        self.assertEqual((self.char().items[0].amount, self.char().coins), (4, 55))

    async def test_a_use_before_the_first_read(self):
        await self.add(helper())
        self.registry = await self.loaded()
        mark = self.registry.mark()
        self.assertFalse(self.registry.track_item_use("c1", SCROLL, 1))
        self.read(helper(), mark=mark)
        self.assertIsNone(self.char().read_at)
        self.read(helper())
        self.assertEqual(self.char().read_at, NOW)


class Desync(unittest.TestCase):
    def make(self, *, behind_s=0.0, per_hour=3_600_000, level=30, **state):
        char = raven_char(
            skills={"strength": (0, level)},
            state_extra={"expPerHour": per_hour, "task": "Fighting", "taskArgument": "Strength", **state},
        )
        by_exp = char.training_stats[0].total_exp_for_level / max(per_hour, 1) * 3600
        char.estimated_level_time = char.time_recieved + timedelta(seconds=by_exp - behind_s)
        return char

    def test_a_character(self):
        self.assertAlmostEqual(character_desync_s(self.make(behind_s=42)), 42, places=3)

    def test_characters_that_cannot_tell(self):
        self.assertIsNone(character_desync_s(self.make(per_hour=0)))
        self.assertIsNone(character_desync_s(self.make(level=999)))
        idle = self.make()
        idle.training_stats = []
        self.assertIsNone(character_desync_s(idle))
        far = self.make()
        far.estimated_level_time = far.time_recieved + timedelta(days=4000)
        self.assertIsNone(character_desync_s(far))
        self.assertEqual(desync_error_s(timedelta(1), 0), float("inf"))

    def test_trimmed_mean(self):
        self.assertEqual(trimmed_mean([1000, 1, 2, 3, -1000]), 2)
        self.assertEqual(trimmed_mean([4, 6]), 5)

    def test_towns(self):
        chars = [
            helper("c1", town_id="a", desync_s=10.0), helper("c2", town_id="a", desync_s=20.0),
            helper("c3", town_id="a", desync_s=999.0, read_at=NOW - 121),  # too long before the newest
            helper("c4", town_id="b", desync_s=5.0, read_at=NOW - 500),
            helper("c5", town_id="c"), helper("c6", desync_s=1.0),
        ]
        self.assertEqual(town_desyncs(chars, NOW), {"a": 15.0})
        self.assertEqual(town_desyncs(chars, NOW + 301), {})
        self.assertEqual(town_desyncs([], NOW), {})


class Reading(RegistryCase):
    async def test_a_character(self):
        char = to_helper_character(raven_char(
            coins=12, items=[make_item("Raid Scroll", 3), make_item("Rune Helmet", equipped=True)],
        ))
        self.assertEqual((char.char_id, char.login, char.index, char.coins), ("char-main", "alice", 1, 12))
        self.assertEqual([(i.name, i.amount) for i in char.items], [("Raid Scroll", 3)])
        self.assertEqual(char.training, "Strength")

    async def test_reads_three_characters(self):
        first = raven_char()
        rf = FakeRavenNest({("10", "1"): first, ("10", "2"): first, ("10", "3"): KeyError("id")})
        read = await read_account(rf, "10")
        self.assertEqual([c.index for c in read.characters], [1])
        self.assertEqual(len(read.errors), 1)
        self.assertEqual(len(rf.calls), 3)

    async def test_another_accounts_character_is_refused(self):
        read = await read_account(FakeRavenNest({("11", "1"): raven_char()}), "11")
        self.assertEqual((read.characters, len(read.errors)), ([], 1))

    async def test_not_logged_in_is_an_error_not_an_empty_account(self):
        rf = FakeRavenNest()
        rf._auth = ""
        read = await read_account(rf, "10")
        self.assertTrue(read.errors)
        self.assertEqual(rf.calls, [])

    async def test_a_request_that_hangs_is_left_running(self):
        release = asyncio.Event()
        ended = []

        class Slow(FakeRavenNest):
            async def get_character(self, twitch_id, number=1):
                await release.wait()
                ended.append(number)

        read = await read_account(Slow(), "10", timeout=0.01)
        self.assertEqual(len(read.errors), 3)
        with mock.patch.object(refresh, "UNANSWERED_LIMIT", 3):
            self.assertIn("never ended", (await read_account(FakeRavenNest(), "10")).errors[0])
        release.set()
        await asyncio.sleep(0.01)
        self.assertEqual(len(ended), 3)
        self.assertEqual(refresh._unanswered, set())

    def refresher(self, rf) -> HelperRefresher:
        return HelperRefresher(SimpleNamespace(rfapi=rf, ravennest_is_online=True, channels=[]), self.registry)

    async def test_a_round(self):
        await self.add(helper("char-main", scrolls=0))
        self.assertTrue(await self.refresher(FakeRavenNest({("10", "1"): raven_char(coins=77)})).refresh_round())
        self.assertEqual(self.char("char-main").coins, 77)
        self.assertEqual(self.registry.last_round_at, NOW)

    async def test_an_outage_keeps_everything(self):
        rf = FakeRavenNest()
        for i in range(10):
            await self.add(helper(f"c{i}", str(i), f"user{i}"), login=f"user{i}", twitch_id=str(i))
            rf.characters |= {(str(i), str(n)): OSError("down") for n in (1, 2, 3)}
        before = self.registry.characters()
        with self.assertLogs("bot.helpers.refresh", "WARNING"):
            self.assertFalse(await self.refresher(rf).refresh_round())
        self.assertEqual(self.registry.characters(), before)
        self.assertEqual(len(rf.calls), 18)  # three pairs, then it stops asking
        self.assertIsNone(self.registry.last_round_at)

    async def test_logs_in_again(self):
        await self.add(helper())
        rf = FakeRavenNest()
        rf._auth = ""
        with self.assertLogs("bot.helpers.refresh", "WARNING"):
            self.assertFalse(await self.refresher(rf).refresh_round())
        await asyncio.sleep(0)
        self.assertEqual(rf.logins, 1)


def entry(char_id="c1", user_name="Alice", index=1, channel_id="a", items=5, at=NOW) -> dict:
    return {"id": char_id, "user_name": user_name, "index": index, "channel_id": channel_id,
            "last_update_time": at, "total_item_count": items}


class FakeMultichat:
    def __init__(self, entries, *, scrolls=5, coins=100, desync=None):
        self.entries, self.scrolls, self.coins, self.desync = entries, scrolls, coins, desync or {}
        self.status = 200

    def _answer(self, data):
        return {"status": self.status, "data": data} if self.status == 200 else {"status": 500, "error": "down"}

    async def get_char_info(self):
        return self._answer(self.entries)

    async def get_scroll_counts(self, _town):
        return self._answer({"channel": {"Raid Scroll": self.scrolls}, "total": {}})

    async def get_char_coins(self, _town):
        return self._answer([{"twitch_id": "10", "coins": self.coins}])

    async def get_desync_info(self):
        return self._answer({"towns": self.desync, "last_updated": NOW})


class Comparing(RegistryCase):
    def test_characters(self):
        ours = [
            helper("same", town_id="a"), helper("moved", town_id="b"), helper("ours"),
            helper("items", town_id="a", scrolls=5000), helper("stale", town_id="a", read_at=None),
        ]
        theirs = [
            entry("SAME", items=100), entry("same", "OldName", items=9999, at=NOW - 1), entry("moved"),
            entry("theirs"), entry("gone", at=NOW - 9999), entry("items"), entry("stale"),
        ]
        compared, differences = compare_characters(ours, theirs, NOW, {"a": "abc"})
        self.assertEqual(compared, 3)
        self.assertEqual(set(differences), {
            "town moved", "only registry ours", "only multichat theirs", "items items", "old stale",
        })
        self.assertIn("multichat says abc", differences["town moved"])

    async def test_logs_a_lasting_difference_once(self):
        await self.add(helper(desync_s=1.0))
        self.registry.place({"a": {"c1"}})
        multichat = FakeMultichat([entry()], scrolls=4, desync={"a": 60.0})
        comparison = MultichatComparison(self.registry, client=multichat, clock=lambda: NOW)
        self.assertIsNone(await comparison.compare())  # nothing read yet
        self.registry.finish_round()
        self.assertEqual((await comparison.compare()).differences, ())
        with self.assertLogs("bot.helpers.compare", "INFO") as logs:
            result = await comparison.compare()
        self.assertEqual(len(logs.output), 2)
        self.assertEqual(len(result.differences), 2)
        with self.assertNoLogs("bot.helpers.compare", "INFO"):
            await comparison.compare()
        multichat.scrolls = 5
        with self.assertLogs("bot.helpers.compare", "INFO") as logs:
            result = await comparison.compare()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("No longer", logs.output[0])
        self.assertEqual(len(result.differences), 1)

    async def test_multichat_away(self):
        await self.add(helper())
        self.registry.finish_round()
        multichat = FakeMultichat([entry()])
        multichat.status = 500
        comparison = MultichatComparison(self.registry, client=multichat, clock=lambda: NOW)
        with self.assertLogs("bot.helpers.compare", "WARNING"):
            self.assertIsNone(await comparison.compare())
        with self.assertNoLogs("bot.helpers.compare", "WARNING"):
            await comparison.compare()


class Import(AsyncTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{folder.name}/test.db")
        self.addAsyncCleanup(self.engine.dispose)
        self.folder = Path(folder.name)
        self.towns = {"10": ["a", "b", None, "c"], "11": ["a", None, None]}
        self.names = {"10": "oldname"}
        self.reads = {
            "10": AccountRead([helper("c1", login="alice"), helper("c3", login="alice", index=3)]),
            "11": AccountRead([helper("c4", "11", "potatbotat")]),
        }

    async def run_import(self, dry_run=False):
        return await import_helpers.import_accounts(
            self.engine, self.towns, self.names, self.reads, dry_run=dry_run,
        )

    async def rows(self):
        async with AsyncSession(self.engine) as session:
            accounts = (await session.execute(select(models.HelperAccount))).scalars().all()
            characters = (await session.execute(select(models.HelperCharacter))).scalars().all()
        return ({a.twitch_id: (a.login, a.never_random) for a in accounts},
                {c.char_id: (c.twitch_id, c.char_index, c.town_id) for c in characters})

    async def test_import_and_again(self):
        report = await self.run_import()
        self.assertEqual((report.accounts_added, report.characters_added), (2, 3))
        expected = (
            {"10": ("alice", False), "11": ("potatbotat", True)},
            {"c1": ("10", 1, "a"), "c3": ("10", 3, None), "c4": ("11", 1, "a")},
        )
        self.assertEqual(await self.rows(), expected)
        notes = "\n".join(report.notes)
        for text in ("oldname (10) is called alice", "unnamed account (11)", "alice #2 is in town b",
                     "alice #4 is in town c", "4 character slots", "alice #3 has no town", "abrokecube"):
            self.assertIn(text, notes)

        report = await self.run_import()
        self.assertEqual((report.accounts_added, report.accounts_known, report.characters_added), (0, 2, 0))
        self.assertEqual(await self.rows(), expected)

    async def test_again_never_moves_a_character_a_game_showed(self):
        await self.run_import()
        async with AsyncSession(self.engine) as session:
            row = await session.get(models.HelperCharacter, "c1")
            row.town_id, row.town_seen_at = "z", datetime(2026, 12, 1)
            await session.commit()
        self.towns["10"][0] = self.towns["11"][0] = "b"
        report = await self.run_import()
        _, characters = await self.rows()
        self.assertEqual((characters["c1"][2], characters["c4"][2]), ("z", "b"))
        self.assertIn("alice #1 stays in town z", "\n".join(report.notes))

    async def test_dry_run_saves_nothing(self):
        report = await self.run_import(dry_run=True)
        self.assertEqual(report.accounts_added, 2)
        async with self.engine.connect() as conn:
            tables = (await conn.exec_driver_sql("select name from sqlite_master")).all()
        self.assertEqual(tables, [])
        await self.run_import()
        self.names["10"] = "alice"
        self.towns["11"][0] = "b"
        await self.run_import(dry_run=True)
        self.assertEqual((await self.rows())[1]["c4"][2], "a")

    async def test_accounts_that_cannot_be_read_are_left_out(self):
        self.reads["10"].errors.append("OSError: down")
        self.reads["11"] = AccountRead()
        report = await self.run_import()
        self.assertEqual(await self.rows(), ({}, {}))
        self.assertEqual(len(report.failed), 1)
        self.assertIn("(11) has no characters", "\n".join(report.notes))

    async def test_reads_failures_again(self):
        rf = FakeRavenNest({("10", "1"): OSError("down"), ("11", "1"): raven_char(user_id="11")})
        reads = await import_helpers.read_accounts(rf, ["10", "11"])
        self.assertTrue(reads["10"].errors)
        self.assertEqual(len(reads["11"].characters), 1)
        self.assertEqual(sum(call[0] == "11" for call in rf.calls), 3)
        self.assertEqual(sum(call[0] == "10" for call in rf.calls), 9)

    def test_files(self):
        channels, users = self.folder / "channels.json", self.folder / "users.json"
        channels.write_text(json.dumps({"10": ["1", None], "12": []}))
        users.write_text(json.dumps({"10": {"name": "Alice"}, "11": {"name": "bob"}}))
        towns, names = import_helpers.load_files(str(channels), str(users))
        self.assertEqual(towns, {"10": ["1", None], "12": [], "11": []})
        self.assertEqual(names, {"10": "alice", "11": "bob"})
        channels.write_text("[]")  # the bot's own channels.json is a list
        with self.assertRaises(ValueError):
            import_helpers.load_files(str(channels), str(users))

    async def test_the_whole_script(self):
        channels, users = self.folder / "channels.json", self.folder / "users.json"
        channels.write_text(json.dumps({"10": ["1", None, None]}))
        users.write_text(json.dumps({"10": {"name": "alice"}}))
        args = [str(channels), str(users), "--db", f"{self.folder}/test.db"]
        rf = FakeRavenNest({("10", "1"): raven_char()})
        with mock.patch.object(import_helpers.ravenpy, "RavenNest", return_value=rf), mock.patch("builtins.print"):
            self.assertEqual(await import_helpers.main(args), 1)  # no such database
            (self.folder / "test.db").touch()
            self.assertEqual(await import_helpers.main([*args, "--dry-run"]), 0)
            self.assertEqual(await import_helpers.main(args), 0)
        self.assertEqual((await self.rows())[1], {"char-main": ("10", 1, "1")})


class Commands(HelperCogCase, RegistryCase):
    cog_classes = (HelpersCog,)

    async def asyncSetUp(self):
        await RegistryCase.asyncSetUp(self)
        await HelperCogCase.asyncSetUp(self)
        self.global_ctx.ravennest = FakeRavenNest({("10", "1"): raven_char()})
        self.global_ctx.ravenfall_manager = SimpleNamespace(
            helpers=self.registry, helper_comparison=None,
            channels=[SimpleNamespace(channel_id="a", channel_name="abc")],
        )
        self.seen = None
        for name, value in (
            ("get_async_session", self.session),
            ("seen_user_id", mock.AsyncMock(side_effect=lambda *_: self.seen)),
        ):
            patcher = mock.patch.object(cog_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def say(self, text, roles=ADMIN):
        return await self.dispatch_joined(text, roles=roles)

    async def test_admins_only(self):
        for text in ("!helper add 10", "!helper remove 10", "!helper list"):
            await self.say(text, {UserRole.MODERATOR, UserRole.USER})
        self.assertEqual(self.registry.accounts(), [])

    async def test_add_and_remove(self):
        reply = await self.say("!helper add 10")
        self.assertIn("Added alice (id 10). Characters: 1 (Main, Strength)", reply)
        self.assertIn("!control", reply)
        self.assertEqual((await self.loaded()).accounts(), [HelperAccount("10", "alice")])
        self.assertIn("already", await self.say("!helper add @Alice"))
        self.assertIn("already", await self.say("!helper add 10"))
        self.assertIn("no longer", await self.say("!helper remove alice"))
        self.assertIn("not a helper account", await self.say("!helper remove alice"))

    async def test_add_refuses(self):
        self.assertIn("no Ravenfall characters", await self.say("!helper add 12"))
        self.global_ctx.ravennest.characters["13", "1"] = OSError("down")
        with self.assertLogs("bot.cogs.helpers", "WARNING"):
            self.assertIn("didn't answer", await self.say("!helper add 13"))
        self.assertIn("Twitch id instead", await self.say("!helper add nobody"))
        self.assertIn("not a Twitch username", await self.say("!helper add no-body"))
        self.assertEqual(self.registry.accounts(), [])

    async def test_add_by_a_login_without_twitch(self):
        self.seen = "10"
        self.assertIn("is called alice now", await self.say("!helper add oldname"))
        self.assertEqual(self.registry.accounts(), [])
        self.assertIn("Added alice", await self.say("!helper add alice"))

    async def test_list(self):
        self.assertIn("no helper accounts", await self.say("!helper list"))
        await self.add(helper(name="Main", training="Fishing", desync_s=3.0))
        self.registry.place({"a": {"c1"}})
        upload = mock.AsyncMock(return_value="https://paste/1")
        with mock.patch.object(cog_module, "upload_to_bin", upload):
            self.assertIn("1 helper accounts, 1 characters ✦ https://paste/1", await self.say("!helper"))
        paste = upload.call_args.args[0]
        for text in ("| alice | 1 | Main | abc | yes | Fishing | 3.0 s |", "Not compared yet"):
            self.assertIn(text, paste)

    async def test_list_of_unread_characters(self):
        await self.add(helper(read_at=None))
        paste = build_list(
            [*self.registry.accounts(), HelperAccount("11", "bob")], self.registry.characters(), {}, None, NOW,
        )
        self.assertIn("| alice | 1 |  | unknown | ? |  |  | not yet |", paste)
        self.assertIn("No characters read yet: bob", paste)

    async def test_not_loaded(self):
        self.global_ctx.ravenfall_manager.helpers = HelperRegistry(self.session)
        self.assertIn("aren't loaded", await self.say("!helper list"))


class Switch(RegistryCase):
    def test_setting_is_off_by_default(self):
        self.assertFalse(Settings.from_env({}).helper_registry_enabled)
        self.assertTrue(Settings.from_env({"HELPER_REGISTRY_ENABLED": "1"}).helper_registry_enabled)

    async def test_the_manager_makes_it_only_when_on(self):
        set_env(self, HELPER_REGISTRY_ENABLED="0")
        manager = RFChannelManager([], None, FakeRavenNest(), {})
        self.assertIsNone(manager.helpers)
        self.assertIsNone(manager.helper_refresher)

        set_env(
            self, HELPER_REGISTRY_ENABLED="1",
            MULTICHAT_COMMAND_SERVER_HOST="multichat.invalid", MULTICHAT_COMMAND_SERVER_PORT="1",
        )
        manager = RFChannelManager([], None, FakeRavenNest({("10", "1"): raven_char(coins=3)}), {})
        await self.add(helper("char-main"))
        manager.helpers._session_factory = self.session
        manager.helper_refresher.start()
        manager.helper_comparison.start()
        for _ in range(200):
            if manager.helpers.last_round_at is not None:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(manager.helpers.characters()[0].coins, 3)
        await manager.helper_comparison.stop()
        await manager.helper_refresher.stop()
        self.assertEqual([t.get_name() for t in asyncio.all_tasks() if t.get_name().startswith("helper-")], [])


if __name__ == "__main__":
    unittest.main()
