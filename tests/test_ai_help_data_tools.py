"""Unit tests for Phase 2 expanded DataAgent tools.

Run with: uv run python -m unittest tests.test_ai_help_data_tools
"""

from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import time
import unittest
from collections import deque
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import ravenpy
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot.ai_help import data_agent as data_agent_module
from bot.ai_help.client import ToolError
from bot.ai_help.data_agent import ALL_TOWN_TABLES, DataAgent
from bot.ai_help.types import AskContext
from bot.commands.global_context import GlobalContext
from database.models import Base, UserCredits
from tests.async_case import AsyncTestCase

CTX = AskContext(
    caller_username="alice",
    caller_user_id="1001",
    caller_role="user",
    channel_name="town1",
    channel_id="100",
    is_managed_town=True,
    message_id="msg-1",
)


def _rich_player(
    name: str,
    *,
    combat: int = 50,
    mining_lvl: int = 40,
    mining_exp: float = 1200.5,
    wc_lvl: int = 60,
    wc_exp: float = 5500.0,
    idle: float = 10.0,
    island: str = "Home",
) -> dict:
    return {
        "id": f"id-{name}",
        "name": name,
        "training": "Mining",
        "taskargument": "",
        "island": island,
        "sailing": False,
        "resting": False,
        "indungeon": False,
        "inraid": False,
        "inarena": False,
        "induel": False,
        "coins": 5000,
        "restedtime": 300,
        "commandidletime": idle,
        "stats": {
            "combatlevel": {"level": combat},
            "mining": {"level": mining_lvl, "currentvalue": mining_lvl, "maxlevel": mining_lvl, "experience": mining_exp},
            "woodcutting": {"level": wc_lvl, "currentvalue": wc_lvl, "maxlevel": wc_lvl, "experience": wc_exp},
        },
    }


class FakeRestartTask:
    def __init__(self, time_left: float = 600.0, *, label: str = "scheduled", finished: bool = False, paused: bool = False, pause_reason: str | None = None):
        self._time_left = time_left
        self.label = label
        self._finished = finished
        self._paused = paused
        self.pause_event_name = pause_reason

    def finished(self) -> bool:
        return self._finished

    def get_time_left(self) -> float:
        return self._time_left

    def paused(self) -> bool:
        return self._paused


class RichFakeTown:
    def __init__(
        self,
        name: str,
        channel_id: str,
        players: list[dict],
        *,
        boost: str = "Mining 50%",
        tier: int = 4,
        game_version: str = "0.9.8.1a",
        restarting: bool = False,
        islands: list[dict] | None = None,
        redeemables: list[dict] | None = None,
        restart_task: FakeRestartTask | None = None,
        scroll_queue: list[object] | None = None,
        scroll_in_use: object | None = None,
    ):
        self.channel_name = name
        self.channel_id = channel_id
        self.players = players
        self.boost = boost
        self.tier = tier
        self.game_version = game_version
        self._restarting = restarting
        self.islands = islands if islands is not None else [
            {"name": "Home", "players": 5, "level": {"skill": 1, "combat": 1}},
            {"name": "Heim", "players": 12, "level": {"skill": 150, "combat": 120}},
        ]
        self.redeemables = redeemables if redeemables is not None else [
            {"itemid": "item-1", "name": "Santa Hat", "description": "Festive hat", "currency": "Christmas Token", "cost": 25},
        ]
        self.event_text = "Idle."
        self.restart_task = restart_task
        self.scroll_queue = deque(scroll_queue or [])
        self.scroll_in_use = scroll_in_use
        self.queries: list[str] = []

    def is_restarting(self) -> bool:
        return self._restarting

    async def get_players(self) -> list[dict]:
        return list(self.players)

    async def get_query(self, query: str, timeout: int = 5, suppress: bool = True):
        self.queries.append(query)
        low = query.lower()
        if "from village" in low:
            return {"name": "My Village", "level": 40, "tier": self.tier, "boost": self.boost}
        if "from session" in low:
            return {"players": len(self.players), "gameversion": self.game_version}
        if "from islands" in low:
            return self.islands
        if "from redeemables" in low:
            return self.redeemables
        if "from players where name = '" in low:
            wanted = low.split("name = '", 1)[1].split("'", 1)[0]
            for p in self.players:
                if p["name"].lower() == wanted:
                    return p
            return None
        for table in ("multiplier", "dungeon", "raid", "ferry", "tower", "pets", "equipment"):
            if f"from {table}" in low:
                return {"table": table}
        return None


class FakeManager:
    def __init__(self, *towns: RichFakeTown):
        self.channels = list(towns)


class Phase2DataAgentTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.town1 = RichFakeTown(
            "town1",
            "100",
            [
                _rich_player("alice", combat=80, mining_lvl=120, mining_exp=5000.0, idle=30.0),
                _rich_player("bob", combat=150, mining_lvl=90, mining_exp=200.0, idle=500.0),
                _rich_player("carol", combat=40, mining_lvl=120, mining_exp=9900.25, idle=5.0),
            ],
            tier=5,
            game_version="0.9.8.1a",
            restart_task=FakeRestartTask(420.0, label="auto", paused=True, pause_reason="Raid"),
            scroll_queue=[
                SimpleNamespace(scroll=SimpleNamespace(name="Dungeon"), user_id="9999"),
                SimpleNamespace(scroll=SimpleNamespace(name="Raid"), user_id="8888"),
                SimpleNamespace(scroll=SimpleNamespace(name="Dungeon"), user_id="7777"),
            ],
            scroll_in_use=SimpleNamespace(scroll=SimpleNamespace(name="Raid")),
        )
        self.town2 = RichFakeTown(
            "town2",
            "200",
            [_rich_player("dave", combat=60)],
            boost="Fishing 30%",
            tier=3,
            game_version="0.9.8.0",
            restarting=True,
        )
        self.rf = SimpleNamespace()
        self.gctx = GlobalContext()
        self.gctx.ravenfall_manager = FakeManager(self.town1, self.town2)
        self.gctx.ravennest = self.rf
        self.tmp = tempfile.TemporaryDirectory()
        values_path = Path(self.tmp.name) / "values.json"
        values_path.write_text(json.dumps({"Rune Sword": 400, "Bristle Logs": 5}), encoding="utf-8")
        self.values_path = str(values_path)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def agent(self) -> DataAgent:
        return DataAgent(None, "data", self.gctx, item_values_path=self.values_path)

    async def test_list_towns_includes_tier_version_restarting_and_fresh_desync(self):
        agent = self.agent()
        fresh_desync = {"status": 200, "data": {"towns": {"100": 4.25, "200": 12.5}, "last_updated": time.time()}}
        with mock.patch.object(data_agent_module.multichat_command, "get_desync_info", mock.AsyncMock(return_value=fresh_desync)):
            towns = await agent.list_towns()

        by_name = {t["channel"]: t for t in towns}
        self.assertEqual(by_name["town1"]["village_tier"], 5)
        self.assertEqual(by_name["town1"]["game_version"], "0.9.8.1a")
        self.assertEqual(by_name["town1"]["desync_s"], 4.25)
        self.assertNotIn("restarting", by_name["town1"])
        self.assertTrue(by_name["town2"]["restarting"])
        self.assertEqual(by_name["town2"]["desync_s"], 12.5)

        # Stale desync (> 5 min old) is omitted cleanly
        stale_desync = {"status": 200, "data": {"towns": {"100": 99.0}, "last_updated": time.time() - 600}}
        with mock.patch.object(data_agent_module.multichat_command, "get_desync_info", mock.AsyncMock(return_value=stale_desync)):
            stale_towns = await agent.list_towns()
        self.assertNotIn("desync_s", stale_towns[0])

    async def test_get_town_state_tables_islands_redeemables_and_rejects_observed_or_settings(self):
        agent = self.agent()
        state = await agent.get_town_state("town1", tables=["islands", "redeemables"])
        self.assertIn("islands", state)
        self.assertIn("redeemables", state)
        self.assertNotIn("raid", state)
        self.assertEqual(state["islands"][1], {"name": "Heim", "players": 12, "skill_level": 150, "combat_level": 120})
        self.assertEqual(state["redeemables"][0]["name"], "Santa Hat")
        self.assertEqual(state["redeemables"][0]["cost"], 25)

        # Explicitly reject 'observed' and 'settings', and 'meters', which freezes the game
        self.assertNotIn("observed", ALL_TOWN_TABLES)
        self.assertNotIn("settings", ALL_TOWN_TABLES)
        self.assertNotIn("meters", ALL_TOWN_TABLES)
        for forbidden in ("observed", "settings", "meters", "unknown_table"):
            with self.assertRaises(ToolError):
                __ = await agent.get_town_state("town1", tables=[forbidden])

    async def test_get_town_state_new_tables_and_player_rows(self):
        agent = self.agent()
        town = self.gctx.ravenfall_manager.channels[0]
        state = await agent.get_town_state("town1", tables=["tower", "pets"])
        self.assertEqual(state["tower"], {"table": "tower"})
        with self.assertRaises(ToolError):
            await agent.get_town_state("town1", tables=["equipment"])
        town.queries.clear()
        await agent.get_town_state("town1", tables=["equipment", "pets"], player="Alice")
        self.assertIn("select * from equipment where player = 'Alice'", town.queries)
        self.assertIn("select * from pets where owner = 'Alice'", town.queries)
        with self.assertRaises(ToolError):
            await agent.get_town_state("town1", tables=["pets"], player="x' or 1=1 --")
        self.assertFalse(any("meters" in q for q in town.queries))

    async def test_get_town_players_sorting_and_player_skill_details(self):
        agent = self.agent()

        by_combat = await agent.get_town_players("town1", sort="level_desc")
        self.assertEqual([p["name"] for p in by_combat["players"]], ["bob", "alice", "carol"])

        by_idle = await agent.get_town_players("town1", sort="idle_desc")
        self.assertEqual([p["name"] for p in by_idle["players"]], ["bob", "alice", "carol"])
        self.assertEqual(by_idle["players"][0]["idle_s"], 500.0)

        # Tie on mining level 120 breaks by mining experience (carol > alice)
        by_mining = await agent.get_town_players("town1", sort="skill:Mining")
        self.assertEqual([p["name"] for p in by_mining["players"]], ["carol", "alice", "bob"])
        self.assertEqual(by_mining["players"][0]["skill"]["level"], 120)
        self.assertEqual(by_mining["players"][0]["skill"]["experience"], 9900.25)

        with self.assertRaises(ToolError):
            __ = await agent.get_town_players("town1", sort="nonsense")

        snap = await agent.get_player_in_town("carol", "town1")
        assert snap is not None
        self.assertEqual(snap["stats"]["mining"], 120)
        self.assertEqual(snap["skill_details"]["mining"]["experience"], 9900.25)
        self.assertEqual(snap["skill_details"]["mining"]["max_level"], 120)

    async def test_item_redeemables_in_lookup_and_list_items_with_live_fallback(self):
        agent = self.agent()
        enum = lambda n: SimpleNamespace(name=n)  # noqa: E731
        token_item = SimpleNamespace(id="tok-1", name="Christmas Token")
        hat_item = SimpleNamespace(
            id="hat-1",
            name="Festive Hat",
            type=enum("Hat"),
            category=enum("Cosmetic"),
            material=None,
            level=1,
            stats=[],
            gear_stats=None,
            effects=[],
            equip_requirements=[],
            soulbound=False,
            enchantments=0,
            sell_price=100,
            buy_price=0,
            craft_skill=None,
            drop_skill=None,
            raid_min_drop=0,
            raid_max_drop=0,
            used_in=[],
            description="A jolly hat.",
            redeemables=[
                SimpleNamespace(
                    currency_item=token_item,
                    currency_item_id="tok-1",
                    cost=15,
                    amount=1,
                    available_date_range="Dec 1 - Dec 31",
                )
            ],
        )

        with mock.patch.object(data_agent_module.ravenpy, "search_item", return_value=[(hat_item, 100)]):
            looked_up = await agent.lookup_item("Festive Hat")
        self.assertEqual(
            looked_up[0]["redeemables"],
            [{"currency": "Christmas Token", "cost": 15, "amount": 1, "available_date_range": "Dec 1 - Dec 31"}],
        )

        # Live fallback when bundled items.json has no redeemables attached yet
        sword = ravenpy.get_item("Rune Sword")
        token = ravenpy.get_item("Christmas Token")
        assert sword is not None and token is not None
        self.rf.get_redeemables = mock.AsyncMock(return_value=[
            ravenpy.ItemRedeemable(
                id="r-1",
                item_id=sword.id,
                currency_item_id=token.id,
                cost=50,
                amount=1,
                available_date_range=None,
                item=sword,
                currency_item=token,
            )
        ])
        # The fallback only runs when no bundled item has redeemables, and a
        # freshly downloaded items.json has them, so strip them from a copy
        bare_items = [copy.copy(i) for i in ravenpy.get_all_items()]
        for i in bare_items:
            i.redeemables = []
        with mock.patch.object(data_agent_module.ravenpy, "get_all_items", return_value=bare_items):
            listed = await agent.list_items(redeemable_only=True)
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["name"], "Rune Sword")
        self.assertEqual(listed["items"][0]["redeemables"], [{"currency": "Christmas Token", "cost": 50, "amount": 1}])
        # Cached on second call
        __ = await agent.list_items(redeemable_only=True)
        self.assertEqual(self.rf.get_redeemables.await_count, 1)

    async def test_marketplace_item_value_global_info_and_highscore(self):
        agent = self.agent()
        now = datetime.now(UTC)
        sword = ravenpy.get_item("Rune Sword")
        assert sword is not None

        self.rf.get_marketplace = mock.AsyncMock(return_value=(
            SimpleNamespace(
                item=sword, amount=2, price_per_item=5000,
                created=now - timedelta(minutes=5), expires=now + timedelta(days=1),
                seller_char_id="s1", enchantments=[], sockets=[],
            ),
        ))
        self.rf.get_item_value = mock.AsyncMock(return_value=ravenpy.MarketplaceItemValue(
            item_id=sword.id, amount=1, min_price=4800.0, max_price=6000.0,
            avg_price=5250.5, available_amount=12, cost_for_amount=4800.0, item=sword,
        ))
        self.rf.get_global_mult = mock.AsyncMock(return_value=SimpleNamespace(
            multiplier=2.0, event_name="Bonus", start_time=now - timedelta(hours=1), end_time=now + timedelta(hours=1),
        ))
        self.rf.get_latest_game_version = mock.AsyncMock(return_value=SimpleNamespace(
            version="0.9.8.1a", description="Latest build", is_alpha=True, is_beta=False, released=now,
        ))
        self.rf.get_hero_leaderboard = mock.AsyncMock(return_value=ravenpy.HeroLeaderboard(
            day=20261202,
            twists=["Fast Enemies"],
            entries=[
                ravenpy.HeroRunRecord(streamer="abrokecube", waves=42, kills=900, seconds=600, reached=now),
            ],
        ))
        self.rf.get_highscore = mock.AsyncMock(return_value=ravenpy.HighScoreBoard(
            players=[
                ravenpy.HighScoreEntry(
                    character_id="c1", character_index=0, player_name="TopMiner",
                    rank=11, skill="Mining", experience=123456.7, level=999,
                )
            ],
            skill="Mining",
            offset=10,
            total=500,
        ))

        mkt = await agent.lookup_marketplace("Rune Sword")
        self.assertEqual(mkt["item_value"]["avg_price"], 5250.5)
        self.assertEqual(mkt["item_value"]["available_amount"], 12)

        info = await agent.get_global_info(include_hero_leaderboard=True, daily_hero=True, hero_limit=5)
        self.assertTrue(info["global_multiplier"]["active"])
        self.assertEqual(info["latest_game_version"]["version"], "0.9.8.1a")
        self.assertEqual(info["hero_daily_leaderboard"]["twists"], ["Fast Enemies"])
        self.assertEqual(info["hero_daily_leaderboard"]["entries"][0]["streamer"], "abrokecube")

        hs = await agent.get_highscore(skill="mining", page=2, per_page=10)
        self.rf.get_highscore.assert_awaited_with(skill="Mining", offset=10, limit=10)
        self.assertEqual(hs["players"][0]["player_name"], "TopMiner")
        self.assertEqual(hs["players"][0]["rank"], 11)

        with self.assertRaises(ToolError):
            __ = await agent.get_highscore(skill="NotASkill")

    async def test_lookup_vendor_and_patreon_thanks(self):
        agent = self.agent()
        sword = ravenpy.get_item("Rune Sword")
        logs = ravenpy.get_item("Bristle Logs")
        assert sword is not None and logs is not None

        def row(item, stock, buy, enchantment=None, market=None):
            return ravenpy.VendorStockItem(
                item_id=item.id, name=item.name, type="OneHandedSword", category=item.category.name,
                enchantment=enchantment, stock=stock, buy_price=buy, sell_price=buy // 2,
                market_price=market, market_sales=3 if market else 0, item=item,
            )

        self.rf.get_vendor_stock = mock.AsyncMock(return_value=[
            row(sword, 2, 9000, enchantment="Power"),
            row(sword, 5, 8000, market=7500),
            row(logs, 0, 10),
        ])
        found = await agent.lookup_vendor("Rune Sword")
        self.assertEqual(found["matched_items"], ["Rune Sword"])
        self.assertEqual([r.get("enchantment") for r in found["rows"]], [None, "Power"])
        self.assertEqual(found["rows"][0]["vendor_buy_price"], 8000)
        self.assertEqual(found["rows"][0]["market_price"], 7500)

        # Out-of-stock rows are left out unless asked for; the stock is fetched once and reused.
        browse = await agent.lookup_vendor(sort="cheapest")
        self.assertEqual([r["item"] for r in browse["rows"]], ["Rune Sword", "Rune Sword"])
        everything = await agent.lookup_vendor(in_stock_only=False, sort="cheapest")
        self.assertEqual(everything["rows"][0]["item"], "Bristle Logs")
        self.assertEqual(self.rf.get_vendor_stock.await_count, 1)
        with self.assertRaises(ToolError):
            __ = await agent.lookup_vendor(sort="random")

        self.rf.get_patreon_thanks = mock.AsyncMock(return_value=[
            ravenpy.PatreonThanks(user_id="u1", name="BigFan", tier=5, tier_name="Phantom", since=2021, active=True),
            ravenpy.PatreonThanks(user_id="u2", name="OldFan", tier=2, tier_name="Rune", since=2019, active=False),
            ravenpy.PatreonThanks(user_id="u3", name="Mystery", tier=0, tier_name="", since=0, active=True),
        ])
        thanks = await agent.get_patreon_thanks()
        self.assertEqual(thanks["total"], 3)
        self.assertEqual(thanks["active"], 2)
        self.assertEqual(thanks["by_tier"], {"Phantom": 1, "Rune": 1, "Unknown": 1})
        self.assertIsNone(thanks["patrons"][2]["since"])
        active = await agent.get_patreon_thanks(active_only=True, min_tier=1)
        self.assertEqual([p["name"] for p in active["patrons"]], ["BigFan"])
        named = await agent.get_patreon_thanks(name="@oldfan")
        self.assertEqual([p["name"] for p in named["patrons"]], ["OldFan"])

    async def test_get_town_bot_state_healthy_no_helpers_and_readonly_credits(self):
        agent = self.agent()
        sword = ravenpy.get_item("Rune Sword")
        logs = ravenpy.get_item("Bristle Logs")
        assert sword is not None and logs is not None

        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as session:
            session.add(UserCredits(user_id=1001, credits=750))
            await session.commit()

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(engine) as session:
                yield session

        fresh_desync = {"status": 200, "data": {"towns": {"100": 3.5}, "last_updated": time.time()}}
        scrolls_ok = {
            "status": 200,
            "data": {
                "channel": {"Dungeon Scroll": 4, "Raid Scroll": 2},
                "total": {"Dungeon Scroll": 10, "Raid Scroll": 6, "Exp Multiplier Scroll": 20},
            },
        }
        coins_ok = {"status": 200, "data": [{"user_name": "helper1", "char_index": 1, "coins": 250_000}]}
        items_ok = {
            "status": 200,
            "data": [{
                "user_name": "helper1",
                "char_index": 1,
                "items": [
                    {"id": sword.id, "amount": 3, "soulbound": False, "equipped": False},
                    {"id": sword.id, "amount": 1, "soulbound": False, "equipped": True},
                    {"id": logs.id, "amount": 500, "soulbound": False, "equipped": False},
                ],
            }],
        }

        with (
            mock.patch.object(data_agent_module, "get_async_session", session_factory),
            mock.patch.object(data_agent_module.multichat_command, "get_desync_info", mock.AsyncMock(return_value=fresh_desync)),
            mock.patch.object(data_agent_module.multichat_command, "get_scroll_counts", mock.AsyncMock(return_value=scrolls_ok)),
            mock.patch.object(data_agent_module.multichat_command, "get_char_coins", mock.AsyncMock(return_value=coins_ok)),
            mock.patch.object(data_agent_module.multichat_command, "get_char_items", mock.AsyncMock(return_value=items_ok)),
        ):
            state = await agent.get_town_bot_state("town1", item_filter="Rune Sword", _caller_user_id="1001")

        self.assertEqual(state["restart"]["seconds_until_restart"], 420)
        self.assertEqual(state["restart"]["pause_reason"], "Raid")
        self.assertEqual(state["scroll_queue"]["length"], 3)
        self.assertEqual(state["scroll_queue"]["in_use"], "Raid")
        self.assertEqual(state["scroll_queue"]["counts_by_type"], {"Dungeon": 2, "Raid": 1})
        self.assertNotIn("9999", json.dumps(state["scroll_queue"]))
        self.assertEqual(state["desync_s"], 3.5)
        self.assertEqual(state["scrolls"]["channel"]["Dungeon Scroll"], 4)
        self.assertEqual(state["shared_stock"]["helper_characters_in_town"], 1)
        self.assertEqual(state["shared_stock"]["coins"], 250_000)
        self.assertEqual(state["shared_stock"]["matched_items"][0], {"item": "Rune Sword", "count": 3, "credit_value": 400})
        self.assertEqual(state["caller_credits"], 750)

        # When 0 helper characters are joined in town AND caller has no DB row -> graceful note + 0 credits WITHOUT inserting a row
        empty_list = {"status": 200, "data": []}
        with (
            mock.patch.object(data_agent_module, "get_async_session", session_factory),
            mock.patch.object(data_agent_module.multichat_command, "get_desync_info", mock.AsyncMock(return_value={"status": 200, "data": {"towns": {}, "last_updated": time.time()}})),
            mock.patch.object(data_agent_module.multichat_command, "get_scroll_counts", mock.AsyncMock(return_value=scrolls_ok)),
            mock.patch.object(data_agent_module.multichat_command, "get_char_coins", mock.AsyncMock(return_value=empty_list)),
            mock.patch.object(data_agent_module.multichat_command, "get_char_items", mock.AsyncMock(return_value=empty_list)),
        ):
            no_helper = await agent.get_town_bot_state("town1", _caller_user_id="2002")

        self.assertEqual(no_helper["shared_stock"]["helper_characters_in_town"], 0)
        self.assertIn("No helper characters", no_helper["shared_stock"]["note"])
        self.assertEqual(no_helper["caller_credits"], 0)

        # Verify strictly read-only: user 2002 was NOT inserted into user_credits
        async with AsyncSession(engine) as session:
            count = (await session.execute(select(func.count()).select_from(UserCredits))).scalar_one()
        self.assertEqual(count, 1)
        await engine.dispose()

    async def test_tool_list_compact_and_kv_cache_stable(self):
        from bot.ai_help.document import DraftDocument

        agent = self.agent()
        first = [t.schema() for t in agent.tools(CTX)]
        second = [t.schema() for t in agent.tools(CTX)]
        self.assertEqual(first, second)
        self.assertLessEqual(len(first), 19)  # 16, plus search_loot, lookup_vendor and get_patreon_thanks
        names = {t["function"]["name"] for t in first}
        self.assertTrue({"get_town_bot_state", "get_global_info", "get_highscore"}.issubset(names))
        self.assertNotIn("get_global_multiplier", names)
        self.assertNotIn("document", names)

        doc = DraftDocument()
        with_doc_first = [t.schema() for t in agent.tools(CTX, document=doc)]
        with_doc_second = [t.schema() for t in agent.tools(CTX, document=doc)]
        self.assertEqual(with_doc_first, with_doc_second)
        self.assertIn("document", {t["function"]["name"] for t in with_doc_first})



class CountingTown(RichFakeTown):
    """A town that counts `get_players` calls and can hold them until released."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.player_calls = 0
        self.gate: asyncio.Event | None = None

    async def get_players(self) -> list[dict]:
        self.player_calls += 1
        if self.gate is not None:
            await self.gate.wait()
        return list(self.players)


def _town_player(i: int) -> dict:
    p = _rich_player(
        f"p{i:03d}",
        combat=10 + i,
        mining_lvl=i,
        island=("Home", "Heim", "Kyo")[i % 3],
    )
    p["training"] = ("Mining", "Woodcutting", "Magic", "Healing")[i % 4]
    p["stats"]["magic"] = {"level": 100 + i}
    p["stats"]["healing"] = {"level": 200 + i}
    p["inraid"] = i % 5 == 0
    return p


class TownPlayersBulkTests(AsyncTestCase):
    """`get_town_players` paging, filters, batch names, skill columns and aggregates."""

    async def asyncSetUp(self):
        self.town = CountingTown("big", "300", [_town_player(i) for i in range(150)])
        self.gctx = GlobalContext()
        self.gctx.ravenfall_manager = FakeManager(self.town)
        self.gctx.ravennest = SimpleNamespace()

    def agent(self, **kwargs) -> DataAgent:
        return DataAgent(None, "data", self.gctx, item_values_path="missing.json", **kwargs)

    async def test_paging_metadata_walks_every_player(self):
        agent = self.agent()
        first = await agent.get_town_players("big")
        self.assertEqual(first["total"], 150)
        self.assertEqual((first["offset"], first["returned"], first["truncated"]), (0, 25, True))
        self.assertEqual(first["next_offset"], 25)

        seen: list[str] = []
        offset = 0
        while True:
            page = await agent.get_town_players("big", limit=60, offset=offset)
            seen.extend(p["name"] for p in page["players"])
            if not page["truncated"]:
                self.assertNotIn("next_offset", page)
                break
            offset = page["next_offset"]
        self.assertEqual(len(seen), 150)
        self.assertEqual(len(set(seen)), 150)

        whole = await agent.get_town_players("big", limit=500)
        self.assertEqual(whole["returned"], 150, "compact rows page up to 200")
        self.assertFalse(whole["truncated"])
        past_end = await agent.get_town_players("big", offset=999)
        self.assertEqual((past_end["returned"], past_end["truncated"], past_end["players"]), (0, False, []))

    async def test_skills_columns_cap_rows_at_100(self):
        agent = self.agent()
        page = await agent.get_town_players("big", skills=["Magic", "healing"], limit=500)
        self.assertEqual(page["returned"], 100)
        self.assertTrue(page["truncated"])
        self.assertEqual(page["next_offset"], 100)
        self.assertEqual(page["players"][0]["skills"], {"magic": 100, "healing": 200})

        combat = await agent.get_town_players("big", skills="combat", usernames=["p007"])
        self.assertEqual(set(combat["players"][0]["skills"]), set(data_agent_module.COMBAT_SKILLS))
        self.assertEqual(combat["players"][0]["skills"]["magic"], 107)
        self.assertIsNone(combat["players"][0]["skills"]["attack"], "a missing skill is null")

        every = await agent.get_town_players("big", skills=["all"], usernames="p001")
        self.assertEqual(
            set(every["players"][0]["skills"]), {"mining", "woodcutting", "magic", "healing"},
            "'all' lists every skill but the combat level",
        )

    async def test_filters_training_island_and_usernames(self):
        agent = self.agent()
        mining = await agent.get_town_players("big", training="mining", limit=200)
        self.assertEqual(mining["total"], 38)
        self.assertTrue(all(p["training"] == "Mining" for p in mining["players"]))

        kyo = await agent.get_town_players("big", island="ky", limit=200)
        self.assertEqual(kyo["total"], 50)
        self.assertTrue(all(p["island"] == "Kyo" for p in kyo["players"]))

        both = await agent.get_town_players("big", training="Magic", island="home", limit=200)
        self.assertTrue(all(p["training"] == "Magic" and p["island"] == "Home" for p in both["players"]))
        self.assertEqual(both["total"], len([i for i in range(150) if i % 4 == 2 and i % 3 == 0]))

        named = await agent.get_town_players("big", usernames=["P010", "@p002", "ghost", "p010"])
        self.assertEqual([p["name"] for p in named["players"]], ["p010", "p002"])
        self.assertEqual(named["total"], 2)
        self.assertEqual(named["not_found"], ["ghost"])

        csv = await agent.get_town_players("big", usernames="p001, p003", sort="level_desc")
        self.assertEqual([p["name"] for p in csv["players"]], ["p003", "p001"])

    async def test_aggregate_covers_every_matching_player(self):
        agent = self.agent()
        result = await agent.get_town_players("big", aggregate=True, skill="Mining", skills=["Magic"])
        self.assertNotIn("players", result)
        self.assertEqual(result["total"], 150)
        agg = result["aggregate"]
        self.assertEqual(agg["combat_level"], {
            "count": 150, "sum": sum(10 + i for i in range(150)), "avg": 84.5,
            "min": 10, "max": 159, "median": 84.5,
        })
        self.assertEqual(agg["by_training"], {"Mining": 38, "Woodcutting": 38, "Healing": 37, "Magic": 37})
        self.assertEqual(agg["by_island"], {"Heim": 50, "Home": 50, "Kyo": 50})
        self.assertEqual(agg["by_status"], {"inraid": 30})
        self.assertEqual(list(agg["skills"]), ["mining", "magic"])
        self.assertEqual(agg["skills"]["mining"]["max"], 149)
        self.assertEqual(agg["skills"]["magic"]["min"], 100)

        filtered = await agent.get_town_players("big", aggregate=True, training="Mining")
        self.assertEqual(filtered["total"], 38)
        self.assertEqual(filtered["aggregate"]["by_training"], {"Mining": 38})
        self.assertNotIn("skills", filtered["aggregate"])

        empty = await agent.get_town_players("big", aggregate=True, island="nowhere")
        self.assertEqual(empty["aggregate"]["combat_level"], {"count": 0})

    async def test_parallel_calls_share_one_players_query(self):
        agent = self.agent()
        self.town.gate = asyncio.Event()
        calls = [
            asyncio.ensure_future(agent.get_town_players("big", training=skill))
            for skill in ("Mining", "Magic", "Healing", "Woodcutting")
        ]
        await asyncio.sleep(0)
        self.town.gate.set()
        results = await asyncio.gather(*calls)
        self.assertEqual(self.town.player_calls, 1)
        self.assertEqual(sum(r["total"] for r in results), 150)

        __ = await agent.get_town_players("big")
        self.assertEqual(self.town.player_calls, 1, "reused within the TTL")

        with mock.patch.object(data_agent_module.time, "monotonic", return_value=time.monotonic() + 60):
            __ = await agent.get_town_players("big")
        self.assertEqual(self.town.player_calls, 2, "fetched again after the TTL")

    async def test_cache_off_and_failed_answer_not_cached(self):
        agent = self.agent(players_cache_ttl=0)
        __ = await agent.get_town_players("big")
        __ = await agent.get_town_players("big")
        self.assertEqual(self.town.player_calls, 2)

        agent = self.agent()
        real = self.town.players
        self.town.get_players = mock.AsyncMock(side_effect=[None, list(real)])  # type: ignore[method-assign]
        with self.assertRaises(ToolError):
            __ = await agent.get_town_players("big")
        answered = await agent.get_town_players("big")
        self.assertEqual(answered["total"], 150)

    async def test_tool_schema_lists_new_arguments(self):
        tools = {t.name: t for t in self.agent().live_data_tools(CTX)}
        props = tools["get_town_players"].parameters["properties"]
        for key in ("offset", "training", "island", "usernames", "skills", "aggregate"):
            self.assertIn(key, props)
        self.assertIn("queries", tools["lookup_item"].parameters["properties"])
        self.assertNotIn("required", tools["lookup_item"].parameters)
        for key in ("soulbound", "offset"):
            self.assertIn(key, tools["list_items"].parameters["properties"])
        self.assertIn("next_offset", data_agent_module.SYSTEM_PROMPT)


class ItemBatchTests(AsyncTestCase):
    """`lookup_item` batches and `list_items` soulbound filter and paging, on real item data."""

    def agent(self) -> DataAgent:
        gctx = GlobalContext()
        gctx.ravenfall_manager = FakeManager()
        return DataAgent(None, "data", gctx, item_values_path="missing.json")

    async def test_lookup_item_batch_keeps_single_form(self):
        agent = self.agent()
        single = await agent.lookup_item("Apple Pie")
        self.assertIsInstance(single, list)
        self.assertEqual(single[0]["name"], "Apple Pie")

        batch = await agent.lookup_item(queries=["Apple Pie", "Abraxas Ore"], limit=1)
        self.assertEqual([r["query"] for r in batch["results"]], ["Apple Pie", "Abraxas Ore"])
        self.assertEqual([r["items"][0]["name"] for r in batch["results"]], ["Apple Pie", "Abraxas Ore"])

        mixed = await agent.lookup_item("Apple Pie", queries="Abraxas Ore, Apple Pie", limit=1)
        self.assertEqual([r["query"] for r in mixed["results"]], ["Apple Pie", "Abraxas Ore"], "deduplicated")

        with self.assertRaises(ToolError):
            __ = await agent.lookup_item()
        with self.assertRaises(ToolError):
            __ = await agent.lookup_item(queries=[f"item {i}" for i in range(30)])

    async def test_list_items_soulbound_filter_and_paging(self):
        agent = self.agent()
        bound = await agent.list_items(soulbound=True, limit=60)
        expected = sum(1 for i in ravenpy.get_all_items() if getattr(i, "soulbound", False))
        self.assertGreater(expected, 0)
        self.assertEqual(bound["total"], expected)
        self.assertTrue(all(row.get("soulbound") for row in bound["items"]))

        tradeable = await agent.list_items(category="Armor", soulbound=False, limit=10)
        self.assertTrue(all("soulbound" not in row for row in tradeable["items"]))

        first = await agent.list_items(category="Armor", limit=10)
        self.assertEqual((first["offset"], first["returned"], first["truncated"]), (0, 10, True))
        self.assertEqual(first["next_offset"], 10)
        second = await agent.list_items(category="Armor", limit=10, offset=first["next_offset"])
        self.assertEqual(second["offset"], 10)
        self.assertFalse({r["name"] for r in first["items"]} & {r["name"] for r in second["items"]})
        last = await agent.list_items(category="Armor", limit=10, offset=first["total"] - 3)
        self.assertEqual((last["returned"], last["truncated"]), (3, False))
        self.assertNotIn("next_offset", last)


if __name__ == "__main__":
    unittest.main()
