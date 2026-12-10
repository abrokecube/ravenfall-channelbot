"""Tests for the !avgcombatlevel command and gate rank helpers."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from bot import eventinfo
from bot.cogs.info import InfoCog
from tests.async_case import AsyncTestCase


def _make_player(name: str, combat_level: int) -> dict:
    return {
        "id": f"id-{name}",
        "name": name,
        "stats": {
            "combatlevel": combat_level,
        },
    }


def _make_ctx() -> tuple[SimpleNamespace, mock.AsyncMock]:
    reply = mock.AsyncMock()
    ctx = SimpleNamespace(message=SimpleNamespace(reply=reply))
    return ctx, reply


def _make_channel(
    players: list[dict] | None,
    *,
    name: str = "town",
    has_new_query_tables: bool = False,
    tower: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        channel_name=name,
        has_new_query_tables=has_new_query_tables,
        get_players=mock.AsyncMock(return_value=players),
        get_tower=mock.AsyncMock(return_value=tower),
    )


class GateRankHelpersTests(unittest.TestCase):
    def test_gate_rank_for_level_boundaries(self) -> None:
        cases = [
            (0, "E"),
            (1, "E"),
            (49, "E"),
            (50, "D"),
            (99, "D"),
            (100, "C"),
            (199, "C"),
            (200, "B"),
            (349, "B"),
            (350, "A"),
            (599, "A"),
            (600, "S"),
            (999, "S"),
        ]
        for level, expected in cases:
            with self.subTest(level=level):
                self.assertEqual(eventinfo.gate_rank_for_level(level), expected)

    def test_tower_gate_rank_cap_matches_game_steps(self) -> None:
        self.assertIsNone(eventinfo.tower_gate_rank_cap(None))
        self.assertEqual(eventinfo.tower_gate_rank_cap({"step": 1, "steps": 100}), "E")
        self.assertEqual(eventinfo.tower_gate_rank_cap({"step": 5, "steps": 100}), "D")
        self.assertEqual(eventinfo.tower_gate_rank_cap({"step": 11, "steps": 100}), "C")
        self.assertEqual(eventinfo.tower_gate_rank_cap({"step": 20, "steps": 100}), "B")
        self.assertEqual(eventinfo.tower_gate_rank_cap({"step": 30, "steps": 100}), "A")
        self.assertEqual(eventinfo.tower_gate_rank_cap({"step": 101, "steps": 100, "allcleared": True}), "S")
        self.assertEqual(eventinfo.tower_gate_rank_cap({"allcleared": True}), "S")

    def test_gate_rank_capped(self) -> None:
        self.assertEqual(eventinfo.gate_rank_capped("A", None), ("A", False))
        self.assertEqual(eventinfo.gate_rank_capped("A", "S"), ("A", False))
        self.assertEqual(eventinfo.gate_rank_capped("A", "A"), ("A", False))
        self.assertEqual(eventinfo.gate_rank_capped("A", "C"), ("C", True))


class AvgCombatLevelCommandTests(AsyncTestCase):
    async def test_offline(self) -> None:
        cog = InfoCog.__new__(InfoCog)
        ctx, reply = _make_ctx()
        channel = _make_channel(None)

        await InfoCog.avgcombatlevel(cog, ctx, channel=channel)

        reply.assert_awaited_once_with("Ravenfall seems to be offline!")

    async def test_no_players(self) -> None:
        cog = InfoCog.__new__(InfoCog)
        ctx, reply = _make_ctx()
        channel = _make_channel([], name="borkedtown")

        await InfoCog.avgcombatlevel(cog, ctx, channel=channel)

        reply.assert_awaited_once_with("No players in borkedtown!")

    async def test_uncapped_uses_integer_average(self) -> None:
        cog = InfoCog.__new__(InfoCog)
        ctx, reply = _make_ctx()
        # (349 + 350) // 2 == 349 -> B-rank, matching GateRun.GroupLevel
        channel = _make_channel(
            [_make_player("alice", 349), _make_player("bob", 350)],
            name="borkedtown",
            has_new_query_tables=False,
        )

        await InfoCog.avgcombatlevel(cog, ctx, channel=channel)

        channel.get_tower.assert_not_awaited()
        reply.assert_awaited_once_with(
            "Average combat level in borkedtown: 349 (B-rank gate)"
        )

    async def test_with_tower_not_capping(self) -> None:
        cog = InfoCog.__new__(InfoCog)
        ctx, reply = _make_ctx()
        channel = _make_channel(
            [_make_player("alice", 200), _make_player("bob", 300)],
            name="borkedtown",
            has_new_query_tables=True,
            tower={"step": 30, "steps": 100, "allcleared": False},
        )

        await InfoCog.avgcombatlevel(cog, ctx, channel=channel)

        channel.get_tower.assert_awaited_once()
        reply.assert_awaited_once_with(
            "Average combat level in borkedtown: 250 (B-rank gate)"
        )

    async def test_with_tower_capping_rank(self) -> None:
        cog = InfoCog.__new__(InfoCog)
        ctx, reply = _make_ctx()
        # Average 450 -> A-rank, tower step 11 (level 115) -> C-rank cap
        channel = _make_channel(
            [_make_player("alice", 400), _make_player("bob", 500)],
            name="borkedtown",
            has_new_query_tables=True,
            tower={"step": 11, "steps": 100, "allcleared": False},
        )

        await InfoCog.avgcombatlevel(cog, ctx, channel=channel)

        channel.get_tower.assert_awaited_once()
        reply.assert_awaited_once_with(
            "Average combat level in borkedtown: 450 (C-rank gate, capped by tower; A-rank uncapped)"
        )

    async def test_s_rank(self) -> None:
        cog = InfoCog.__new__(InfoCog)
        ctx, reply = _make_ctx()
        channel = _make_channel(
            [_make_player("alice", 600), _make_player("bob", 700)],
            name="borkedtown",
            has_new_query_tables=True,
            tower={"step": 101, "steps": 100, "allcleared": True},
        )

        await InfoCog.avgcombatlevel(cog, ctx, channel=channel)

        reply.assert_awaited_once_with(
            "Average combat level in borkedtown: 650 (S-rank gate)"
        )
