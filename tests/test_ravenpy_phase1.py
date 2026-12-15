"""Run with: uv run python -m unittest tests.test_ravenpy_phase1

Unit tests for Phase 1 ravenpy enhancements:
- Persisting redeemables on InternalItemData and Item (single & multiple entries)
- Backwards-compatible loading of legacy item JSON without redeemables
- Public RavenNest read endpoints: get_redeemables, get_highscore,
  get_hero_leaderboard, get_item_value, get_vendor_stock, get_patreon_thanks,
  and get_latest_game_version export.
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from typing import Any
from unittest import mock

import ravenpy
from ravenpy import (
    GameUpdateCheckResult,
    HeroLeaderboard,
    HeroRunRecord,
    HighScoreBoard,
    HighScoreEntry,
    Item,
    ItemRedeemable,
    MarketplaceItemValue,
    PatreonThanks,
    RavenNest,
    Skills,
    VendorStockItem,
)
from ravenpy.modals import InternalItemData, RFItemJson, RFItemRedeemableJson
from ravenpy.ravenpy import _fetch_raw_item_data, _load_item_data
from tests.async_case import AsyncTestCase


def _make_rf_item(
    item_id: str,
    name: str,
    *,
    category: int = 7,
    item_type: int = 28,
) -> RFItemJson:
    return {
        "id": item_id,
        "name": name,
        "description": f"Description for {name}",
        "level": 1,
        "weaponAim": 0,
        "weaponPower": 0,
        "magicAim": 0,
        "magicPower": 0,
        "rangedAim": 0,
        "rangedPower": 0,
        "armorPower": 0,
        "requiredAttackLevel": 0,
        "requiredDefenseLevel": 0,
        "requiredMagicLevel": 0,
        "requiredRangedLevel": 0,
        "requiredSlayerLevel": 0,
        "category": category,
        "type": item_type,
        "material": 0,
        "headMask": 0,
        "maleModelId": None,
        "femaleModelId": None,
        "genericPrefab": "",
        "malePrefab": None,
        "femalePrefab": None,
        "isGenericModel": True,
        "shopBuyPrice": 100,
        "shopSellPrice": 50,
        "soulbound": False,
        "modified": "2026-01-01T00:00:00Z",
    }


def _make_legacy_internal_item(item_id: str, name: str) -> InternalItemData:
    """Create a legacy InternalItemData dict without the 'redeemables' key."""
    return {
        "id": item_id,
        "name": name,
        "description": None,
        "stats": [],
        "level": 1,
        "equip_requirements": [],
        "type": 28,
        "category": 7,
        "material": 0,
        "sell_price": 10,
        "buy_price": 20,
        "enchantments": 0,
        "soulbound": False,
        "modified": None,
        "craft_skill": None,
        "craft_level": 0,
        "min_success_rate": 0,
        "max_success_rate": 0,
        "preperation_time": 0,
        "is_fixed_success_rate": True,
        "craft_fail_item": None,
        "craft_ingredients": [],
        "drop_skill": None,
        "drop_level": 0,
        "drop_chance": 0.0,
        "drop_cooldown": 0,
        "used_in": [],
        "effects": [],
        "raid_drop_month_start": 0,
        "raid_drop_month_length": 0,
        "raid_min_drop": 0.0,
        "raid_max_drop": 0.0,
        "raid_drop_tier": 0,
        "drop_slayer_requirement": 0,
    }


class CraftAmountTests(AsyncTestCase):
    def tearDown(self) -> None:
        ravenpy.load_local_item_data()

    async def test_downloaded_recipes_get_their_amount(self) -> None:
        """RavenNest's recipes don't say how many they make: it comes from internal_game_data.json."""
        leaf_id = "a316d9fd-a873-414d-9f89-0ce192e23e14"
        nugget_id = "fee5e07e-4397-44a9-9e3a-ed0465ce29fc"
        bar_id = "11111111-1111-1111-1111-111111111111"

        def recipe(item_id: str) -> dict[str, object]:
            return {
                "itemId": item_id, "failedItemId": None, "minSuccessRate": 1, "maxSuccessRate": 1,
                "preparationTime": 0, "fixedSuccessRate": True, "requiredLevel": 1, "requiredSkill": 6,
                "ingredients": [{"itemId": nugget_id, "amount": 1}],
            }

        items = [_make_rf_item(leaf_id, "Golden Leaf"), _make_rf_item(nugget_id, "Gold Nugget"),
                 _make_rf_item(bar_id, "Some Bar")]
        rf = RavenNest()
        with (
            mock.patch.object(rf, "_items", new=mock.AsyncMock(return_value=items)),
            mock.patch.object(rf, "_recipes", new=mock.AsyncMock(return_value=[recipe(leaf_id), recipe(bar_id)])),
            mock.patch.object(rf, "_drops", new=mock.AsyncMock(return_value=[])),
            mock.patch.object(rf, "_redeemables", new=mock.AsyncMock(return_value=[])),
        ):
            _load_item_data(await _fetch_raw_item_data(rf))

        amounts = {i.name: i.craft_amount for i in ravenpy.get_all_items()}
        self.assertEqual(amounts, {"Golden Leaf": 10, "Gold Nugget": 1, "Some Bar": 1})


class UnknownItemTests(AsyncTestCase):
    """Items RavenNest added after the item table was loaded."""

    NEW_ID = "00000000-0000-0000-0000-00000000beef"

    def test_character_item_keeps_its_id_and_amount(self) -> None:
        with self.assertLogs("ravenpy", "WARNING") as logs:
            items = [
                ravenpy.CharacterItem(itemId=self.NEW_ID, amount=3, equipped=True, enchantment="POWER:5%")
                for _ in range(2)
            ]
        self.assertEqual(len(logs.output), 1)  # said once
        self.assertEqual((items[0].item.id, items[0].item.name, items[0].amount), (self.NEW_ID, "Unknown item", 3))
        self.assertIsNone(items[0].item.type)
        self.assertEqual(items[0].item, items[1].item)
        self.assertEqual(list(ravenpy.CharacterEquipment(items)), [])
        self.assertIsNone(ravenpy.get_item(self.NEW_ID))

    async def test_marketplace_lists_the_rest(self) -> None:
        known = ravenpy.get_all_items()[0]
        listing = {"amount": 1, "pricePerItem": 5, "created": "2026-12-15T00:00:00", "expires": "2026-12-20T00:00:00"}
        rf = RavenNest("", "")
        rows = [{"itemId": self.NEW_ID, **listing}, {"itemId": known.id, **listing}]
        with mock.patch.object(rf, "_get_marketplace", mock.AsyncMock(return_value=rows)):
            listings = await rf.get_marketplace()
        self.assertEqual({x.item.name for x in listings}, {"Unknown item", known.name})

    def test_black_daggers_drop_as_their_swords(self) -> None:
        for tier in ("Black", "Elder Black"):
            dagger, sword = (ravenpy.get_item(f"{tier} {kind}") for kind in ("Dagger", "Sword"))
            for field in ("raid_min_drop", "raid_max_drop", "raid_drop_tier", "drop_slayer_requirement"):
                with self.subTest(tier=tier, field=field):
                    self.assertEqual(getattr(dagger, field), getattr(sword, field))
            self.assertGreater(dagger.raid_max_drop, 0)


class RedeemablePersistenceTests(AsyncTestCase):
    """Tests for redeemable persistence in _fetch_raw_item_data and _load_item_data."""

    def tearDown(self) -> None:
        ravenpy.load_local_item_data()

    async def test_fetch_and_load_round_trip_single_and_multiple_redeemables(
        self,
    ) -> None:
        token_a_id = "11111111-1111-1111-1111-111111111111"
        token_b_id = "22222222-2222-2222-2222-222222222222"
        reward_single_id = "33333333-3333-3333-3333-333333333333"
        reward_multi_id = "44444444-4444-4444-4444-444444444444"
        plain_item_id = "55555555-5555-5555-5555-555555555555"
        unknown_currency_id = "66666666-6666-6666-6666-666666666666"
        orphaned_item_id = "77777777-7777-7777-7777-777777777777"

        rf_items: list[RFItemJson] = [
            _make_rf_item(token_a_id, "Halloween Token"),
            _make_rf_item(token_b_id, "Winter Token"),
            _make_rf_item(reward_single_id, "Spooky Hat", category=11, item_type=30),
            _make_rf_item(reward_multi_id, "Event Chest", category=13, item_type=29),
            _make_rf_item(plain_item_id, "Plain Rock"),
        ]
        rf_redeemables: list[RFItemRedeemableJson] = [
            {
                "id": "red-1",
                "itemId": reward_single_id,
                "currencyItemId": token_a_id,
                "cost": 25,
                "amount": 1,
                "availableDateRange": "2026-10-01/2026-11-01",
            },
            {
                "id": "red-2",
                "itemId": reward_multi_id,
                "currencyItemId": token_a_id,
                "cost": 10,
                "amount": 1,
                "availableDateRange": None,
            },
            {
                "id": "red-3",
                "itemId": reward_multi_id,
                "currencyItemId": token_b_id,
                "cost": 80,
                "amount": 10,
                "availableDateRange": "2026-12-01/2027-01-01",
            },
            {
                "id": "red-4",
                "itemId": reward_multi_id,
                "currencyItemId": unknown_currency_id,
                "cost": 5,
                "amount": 1,
                "availableDateRange": None,
            },
            {
                "id": "red-orphan",
                "itemId": orphaned_item_id,
                "currencyItemId": token_a_id,
                "cost": 1,
                "amount": 1,
                "availableDateRange": None,
            },
        ]

        rf = RavenNest()
        with (
            mock.patch.object(rf, "_items", new=mock.AsyncMock(return_value=rf_items)),
            mock.patch.object(rf, "_recipes", new=mock.AsyncMock(return_value=[])),
            mock.patch.object(rf, "_drops", new=mock.AsyncMock(return_value=[])),
            mock.patch.object(
                rf, "_redeemables", new=mock.AsyncMock(return_value=rf_redeemables)
            ),
        ):
            raw_items = await _fetch_raw_item_data(rf)

        raw_by_id = {entry["id"]: entry for entry in raw_items}
        self.assertEqual(len(raw_by_id[reward_single_id].get("redeemables", [])), 1)
        self.assertEqual(len(raw_by_id[reward_multi_id].get("redeemables", [])), 3)
        self.assertEqual(raw_by_id[plain_item_id].get("redeemables", []), [])
        self.assertNotIn(orphaned_item_id, raw_by_id)

        _load_item_data(raw_items)

        token_a = ravenpy.get_item(token_a_id)
        token_b = ravenpy.get_item(token_b_id)
        single_item = ravenpy.get_item(reward_single_id)
        multi_item = ravenpy.get_item(reward_multi_id)
        plain_item = ravenpy.get_item(plain_item_id)

        self.assertIsNotNone(single_item)
        self.assertIsNotNone(multi_item)
        self.assertIsNotNone(plain_item)
        assert single_item is not None
        assert multi_item is not None
        assert plain_item is not None

        self.assertEqual(len(single_item.redeemables), 1)
        self.assertIs(single_item.redeemable, single_item.redeemables[0])
        assert single_item.redeemable is not None
        self.assertEqual(single_item.redeemable.id, "red-1")
        self.assertIs(single_item.redeemable.item, single_item)
        self.assertIs(single_item.redeemable.currency_item, token_a)
        self.assertEqual(single_item.redeemable.currency_item_id, token_a_id)
        self.assertEqual(single_item.redeemable.cost, 25)
        self.assertEqual(single_item.redeemable.amount, 1)
        self.assertEqual(
            single_item.redeemable.available_date_range, "2026-10-01/2026-11-01"
        )

        self.assertEqual(len(multi_item.redeemables), 3)
        self.assertIs(multi_item.redeemable, multi_item.redeemables[0])
        self.assertIs(multi_item.redeemables[0].currency_item, token_a)
        self.assertIs(multi_item.redeemables[1].currency_item, token_b)
        self.assertEqual(multi_item.redeemables[1].cost, 80)
        self.assertEqual(multi_item.redeemables[1].amount, 10)
        self.assertIsNone(multi_item.redeemables[2].currency_item)
        self.assertEqual(multi_item.redeemables[2].currency_item_id, unknown_currency_id)

        self.assertEqual(plain_item.redeemables, [])
        self.assertIsNone(plain_item.redeemable)

    def test_legacy_item_json_without_redeemables_loads_cleanly(self) -> None:
        legacy_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        legacy_item = _make_legacy_internal_item(legacy_id, "Legacy Sword")
        self.assertNotIn("redeemables", legacy_item)

        _load_item_data([legacy_item])
        loaded = ravenpy.get_item(legacy_id)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.redeemables, [])
        self.assertIsNone(loaded.redeemable)

    def test_bundled_items_json_loads_with_empty_redeemables_default(self) -> None:
        ravenpy.load_local_item_data()
        items = ravenpy.get_all_items()
        self.assertGreater(len(items), 0)
        self.assertEqual(items[0].redeemables, [])
        self.assertIsNone(items[0].redeemable)


class RavenNestPublicEndpointsTests(AsyncTestCase):
    """Tests for Phase 1 public RavenNest read endpoints."""

    def tearDown(self) -> None:
        ravenpy.load_local_item_data()

    async def test_get_redeemables_resolves_items_and_handles_missing(self) -> None:
        token_id = "10000000-0000-0000-0000-000000000001"
        prize_id = "10000000-0000-0000-0000-000000000002"
        unknown_id = "10000000-0000-0000-0000-000000000099"

        _load_item_data(
            [
                _make_legacy_internal_item(token_id, "Event Token"),
                _make_legacy_internal_item(prize_id, "Event Pet"),
            ]
        )

        payload: list[RFItemRedeemableJson] = [
            {
                "id": "r-1",
                "itemId": prize_id,
                "currencyItemId": token_id,
                "cost": 50,
                "amount": 1,
                "availableDateRange": None,
            },
            {
                "id": "r-2",
                "itemId": unknown_id,
                "currencyItemId": token_id,
                "cost": 10,
                "amount": 2,
                "availableDateRange": "2026-12-01/2026-12-31",
            },
        ]

        rf = RavenNest()
        with mock.patch.object(rf, "_get", new=mock.AsyncMock(return_value=payload)) as m:
            redeemables = await rf.get_redeemables()

        m.assert_awaited_once_with("/Items/redeemable")
        self.assertEqual(len(redeemables), 2)
        self.assertIsInstance(redeemables[0], ItemRedeemable)
        self.assertIs(redeemables[0].item, ravenpy.get_item(prize_id))
        self.assertIs(redeemables[0].currency_item, ravenpy.get_item(token_id))
        self.assertEqual(redeemables[0].cost, 50)
        self.assertIsNone(redeemables[1].item)
        self.assertEqual(redeemables[1].item_id, unknown_id)
        self.assertEqual(redeemables[1].amount, 2)
        self.assertEqual(redeemables[1].available_date_range, "2026-12-01/2026-12-31")

    async def test_get_highscore_overall_and_pagination(self) -> None:
        payload: dict[str, Any] = {
            "players": [
                {
                    "characterIndex": 0,
                    "characterId": "c1",
                    "playerName": "Alice",
                    "rank": 1,
                    "skill": "all",
                    "experience": 987654321.0,
                    "level": 1800,
                    "dateReached": "2026-05-01T12:30:00Z",
                    "orderAchieved": 1,
                }
            ],
            "skill": "All",
            "offset": 20,
            "total": 5000,
        }
        rf = RavenNest()
        with mock.patch.object(rf, "_get", new=mock.AsyncMock(return_value=payload)) as m:
            board = await rf.get_highscore(offset=20, limit=15)

        # HighScoreController: paged/{offset}/{skip} -> HighScoreManager(skip=offset, take=limit)
        m.assert_awaited_once_with("/HighScore/paged/20/15")
        self.assertIsInstance(board, HighScoreBoard)
        self.assertEqual(board.skill, "All")
        self.assertEqual(board.offset, 20)
        self.assertEqual(board.total, 5000)
        self.assertEqual(len(board.players), 1)
        entry = board.players[0]
        self.assertIsInstance(entry, HighScoreEntry)
        self.assertEqual(entry.player_name, "Alice")
        self.assertEqual(entry.character_id, "c1")
        self.assertEqual(entry.character_index, 0)
        self.assertEqual(entry.rank, 1)
        self.assertEqual(entry.level, 1800)
        self.assertEqual(entry.experience, 987654321.0)
        self.assertEqual(entry.order_achieved, 1)
        self.assertEqual(entry.date_reached, datetime(2026, 5, 1, 12, 30, 0, tzinfo=UTC))

    async def test_get_highscore_per_skill_enum_and_string(self) -> None:
        payload: dict[str, Any] = {
            "players": [
                {
                    "characterIndex": 1,
                    "characterId": "c2",
                    "playerName": "Bob",
                    "rank": 1,
                    "skill": "Mining",
                    "experience": 12345.0,
                    "level": 999,
                    "dateReached": "2026-06-15T08:00:00",
                    "orderAchieved": 4,
                }
            ],
            "skill": "Mining",
            "offset": 10,
            "total": 250,
        }
        rf = RavenNest()
        with mock.patch.object(rf, "_get", new=mock.AsyncMock(return_value=payload)) as m:
            board_enum = await rf.get_highscore(skill=Skills.Mining, offset=10, limit=5)

        m.assert_awaited_once_with("/HighScore/paged/Mining/10/5")
        self.assertEqual(board_enum.skill, "Mining")
        self.assertEqual(
            board_enum.players[0].date_reached,
            datetime(2026, 6, 15, 8, 0, 0, tzinfo=UTC),
        )

        with mock.patch.object(rf, "_get", new=mock.AsyncMock(return_value={})) as m2:
            empty_board = await rf.get_highscore(skill=Skills.All)

        m2.assert_awaited_once_with("/HighScore/paged/0/100")
        self.assertEqual(empty_board, HighScoreBoard(players=[], skill="All", offset=0, total=0))

    async def test_get_hero_leaderboard_all_time_and_daily(self) -> None:
        all_time_payload: dict[str, Any] = {
            "day": 0,
            "twists": None,
            "entries": [
                {
                    "streamer": "HeroStreamer",
                    "waves": 62,
                    "kills": 1400,
                    "seconds": 2100,
                    "reached": "2026-11-20T18:45:00Z",
                }
            ],
        }
        daily_payload: dict[str, Any] = {
            "day": 20261202,
            "twists": ["Hunters", "Blessed-steel"],
            "entries": [
                {
                    "streamer": "DailyChamp",
                    "waves": 30,
                    "kills": 620,
                    "seconds": 950,
                    "reached": "2026-12-02T14:00:00Z",
                }
            ],
        }
        rf = RavenNest()

        with mock.patch.object(
            rf, "_get", new=mock.AsyncMock(return_value=all_time_payload)
        ) as m_all:
            all_time = await rf.get_hero_leaderboard()

        m_all.assert_awaited_once_with("/Quests/hero/leaderboard")
        self.assertIsInstance(all_time, HeroLeaderboard)
        self.assertEqual(all_time.day, 0)
        self.assertEqual(all_time.twists, [])
        self.assertEqual(len(all_time.entries), 1)
        self.assertIsInstance(all_time.entries[0], HeroRunRecord)
        self.assertEqual(all_time.entries[0].streamer, "HeroStreamer")
        self.assertEqual(all_time.entries[0].waves, 62)
        self.assertEqual(
            all_time.entries[0].reached, datetime(2026, 11, 20, 18, 45, 0, tzinfo=UTC)
        )

        with mock.patch.object(
            rf, "_get", new=mock.AsyncMock(return_value=daily_payload)
        ) as m_daily:
            daily = await rf.get_hero_leaderboard(daily=True)

        m_daily.assert_awaited_once_with("/Quests/hero/daily/leaderboard")
        self.assertEqual(daily.day, 20261202)
        self.assertEqual(daily.twists, ["Hunters", "Blessed-steel"])
        self.assertEqual(daily.entries[0].streamer, "DailyChamp")
        self.assertEqual(daily.entries[0].kills, 620)
        self.assertEqual(daily.entries[0].seconds, 950)

    async def test_get_item_value_by_id_and_item_instance(self) -> None:
        item_id = "20000000-0000-0000-0000-000000000001"
        _load_item_data([_make_legacy_internal_item(item_id, "Rune Ore")])
        loaded_item = ravenpy.get_item(item_id)
        assert loaded_item is not None

        payload: dict[str, Any] = {
            "minPrice": 120.0,
            "maxPrice": 300.0,
            "avgPrice": 185.5,
            "availableAmount": 420,
            "costForAmount": 3100.0,
        }
        rf = RavenNest()

        with mock.patch.object(rf, "_get", new=mock.AsyncMock(return_value=payload)) as m:
            val = await rf.get_item_value(item_id, amount=25)

        m.assert_awaited_once_with(f"/Marketplace/v2/value/{item_id}/25")
        self.assertIsInstance(val, MarketplaceItemValue)
        self.assertEqual(val.item_id, item_id)
        self.assertEqual(val.amount, 25)
        self.assertEqual(val.min_price, 120.0)
        self.assertEqual(val.max_price, 300.0)
        self.assertEqual(val.avg_price, 185.5)
        self.assertEqual(val.available_amount, 420)
        self.assertEqual(val.cost_for_amount, 3100.0)
        self.assertIs(val.item, loaded_item)

        with mock.patch.object(rf, "_get", new=mock.AsyncMock(return_value={})) as m2:
            val_from_item = await rf.get_item_value(loaded_item)

        m2.assert_awaited_once_with(f"/Marketplace/v2/value/{item_id}/1")
        self.assertEqual(val_from_item.available_amount, 0)
        self.assertIs(val_from_item.item, loaded_item)

    async def test_get_vendor_stock(self) -> None:
        item_id = "20000000-0000-0000-0000-000000000002"
        _load_item_data([_make_legacy_internal_item(item_id, "Rune Sword")])
        loaded_item = ravenpy.get_item(item_id)
        assert loaded_item is not None

        payload: list[dict[str, Any]] = [
            {
                "itemId": item_id,
                "name": "Rune Sword",
                "type": "OneHandedSword",
                "category": "Weapon",
                "enchantment": None,
                "stock": 479,
                "buyPrice": 4959,
                "sellPrice": 1653,
                "marketPrice": None,
                "marketSales": 0,
            },
            {
                "itemId": "30000000-0000-0000-0000-000000000003",
                "name": "Not Loaded",
                "type": "Chest",
                "category": "Armor",
                "enchantment": "Power+5%",
                "stock": 3692,
                "buyPrice": 20800,
                "sellPrice": 2021,
                "marketPrice": 18000,
                "marketSales": 3,
            },
        ]
        rf = RavenNest()

        with mock.patch.object(rf, "_get", new=mock.AsyncMock(return_value=payload)) as m:
            stock = await rf.get_vendor_stock()

        m.assert_awaited_once_with("/Vendor")
        self.assertEqual(
            stock[0],
            VendorStockItem(
                item_id=item_id,
                name="Rune Sword",
                type="OneHandedSword",
                category="Weapon",
                enchantment=None,
                stock=479,
                buy_price=4959,
                sell_price=1653,
                market_price=None,
                market_sales=0,
                item=loaded_item,
            ),
        )
        self.assertEqual(stock[1].enchantment, "Power+5%")
        self.assertEqual(stock[1].market_price, 18000)
        self.assertEqual(stock[1].market_sales, 3)
        self.assertIsNone(stock[1].item)

        with mock.patch.object(rf, "_get", new=mock.AsyncMock(return_value={})):
            self.assertEqual(await rf.get_vendor_stock(), [])

    async def test_get_patreon_thanks(self) -> None:
        payload: list[dict[str, Any]] = [
            {
                "userId": "40000000-0000-0000-0000-000000000004",
                "name": "SomePatron",
                "tier": 5,
                "tierName": "Phantom",
                "since": 2021,
                "active": False,
            },
            {
                "userId": "50000000-0000-0000-0000-000000000005",
                "name": "Unknown",
                "tier": 0,
                "tierName": None,
                "since": 0,
                "active": True,
            },
        ]
        rf = RavenNest()

        with mock.patch.object(rf, "_get", new=mock.AsyncMock(return_value=payload)) as m:
            thanks = await rf.get_patreon_thanks()

        m.assert_awaited_once_with("/Patreon/thanks")
        self.assertEqual(
            thanks,
            [
                PatreonThanks(
                    user_id="40000000-0000-0000-0000-000000000004",
                    name="SomePatron",
                    tier=5,
                    tier_name="Phantom",
                    since=2021,
                    active=False,
                ),
                PatreonThanks(
                    user_id="50000000-0000-0000-0000-000000000005",
                    name="Unknown",
                    tier=0,
                    tier_name="",
                    since=0,
                    active=True,
                ),
            ],
        )

        with mock.patch.object(rf, "_get", new=mock.AsyncMock(return_value={})):
            self.assertEqual(await rf.get_patreon_thanks(), [])

    def test_public_exports_and_game_version_method(self) -> None:
        self.assertIs(ravenpy.GameUpdateCheckResult, GameUpdateCheckResult)
        self.assertTrue(callable(RavenNest.get_latest_game_version))
        self.assertIs(ravenpy.Item, Item)


if __name__ == "__main__":
    __ = unittest.main()
