"""Run with: python -m unittest tests.test_helper_text

The ported ravenhelper-bot text commands (`?materials`, `?skills`, `?islands`,
...) and the raveninfo ones (`?multiplier`, `?ravenresponsetime`).
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

import ravenpy

from bot.cogs.helper.raveninfo import HelperRavenInfoCog
from bot.cogs.helper.text import HelperTextCog
from tests.helper_case import HelperCogCase, iso
from tests.test_channel_bugfixes import set_env


class HelperTextTests(HelperCogCase):
    cog_classes = (HelperTextCog,)

    async def test_materials_generic(self):
        out = await self.dispatch_joined("?materials")
        self.assertTrue(out.startswith("/me Minimum level to equip 🧱 Bronze/Iron - 1"))
        self.assertIn("Atlarus - 400", out)
        self.assertIn("use ?ematerials", out)
        self.assertNotIn("Requires", out)

    async def test_materials_form_alias_shows_the_form(self):
        out = await self.dispatch_joined("?sword")
        self.assertIn("[1h Sword] ⚔️", out)
        self.assertIn("| Requires 3 bars |", out)

    async def test_materials_weapon_and_shield(self):
        weapon = await self.dispatch_joined("?weapons")
        self.assertIn("[Weapon] ⚔️", weapon)
        self.assertIn("Requires 3-5 bars", weapon)
        shield = await self.dispatch_joined("?shields")
        self.assertIn("[Shield] 🛡️", shield)
        self.assertIn("Requires 4 bars", shield)

    async def test_ematerials_generic_and_form(self):
        generic = await self.dispatch_joined("?ematerials")
        self.assertTrue(generic.startswith("/me Minimum level to equip Elder 🧱 E.Bronze - 500"))
        self.assertIn("E.Atlarus - 999", generic)
        self.assertNotIn("Requires", generic)

        sword = await self.dispatch_joined("?esword")
        self.assertIn("[Elder 1h Sword] ⚔️", sword)
        self.assertIn("| Requires 3 bars", sword)

        axe = await self.dispatch_joined("?e2haxe")
        self.assertIn("[Elder 2h Axe] 🪓", axe)

    async def test_skills_and_alias(self):
        for invocation in ("?skills", "?skill", "?train"):
            out = await self.dispatch_joined(invocation)
            self.assertIn("Skills you can train ✦", out)
            self.assertIn("Other: Sailing", out)

    async def test_islands(self):
        out = await self.dispatch_joined("?islands")
        self.assertIn("🏝️ Destinations:", out)
        self.assertIn("Eldara - 700+", out)
        alias = await self.dispatch_joined("?destination")
        self.assertEqual(alias, out)

    async def test_otherskills_names_the_invoked_skill_and_hints(self):
        mining = await self.dispatch_joined("?mining")
        self.assertIn("level ranges to train Mining:", mining)
        self.assertIn("| To see ore mining levels, use ?ore", mining)

        gathering = await self.dispatch_joined("?gathering")
        self.assertIn("| To see item gathering levels, use ?forage", gathering)

        farming = await self.dispatch_joined("?farming")
        self.assertIn("| To see crop farming levels, use ?crops", farming)

        fishing = await self.dispatch_joined("?fishing")
        self.assertIn("| To see fish catching levels, use ?fish", fishing)

        woodcutting = await self.dispatch_joined("?woodcutting")
        self.assertIn("| To see tree chopping levels, use ?wood", woodcutting)

        generic = await self.dispatch_joined("?otherskills")
        self.assertIn("level ranges to train Otherskills:", generic)
        self.assertNotIn("|", generic)

    async def test_combatskills(self):
        out = await self.dispatch_joined("?combatskills")
        self.assertIn("You can train any combat skill", out)
        self.assertIn("Heim - 300-700", out)
        for alias in ("?combat", "?attack", "?atk", "?defense", "?strength", "?magic", "?ranged", "?healing"):
            self.assertIn("You can train any combat skill", await self.dispatch_joined(alias))

    async def test_sailing_enchanting_slayer_sourcecode(self):
        self.assertIn("Train Sailing", await self.dispatch_joined("?sailing"))
        self.assertIn("Enchanting is a clan skill", await self.dispatch_joined("?enchanting"))
        self.assertIn("Train Slayer by joining Raids and Dungeons", await self.dispatch_joined("?slayer"))
        source = await self.dispatch_joined("?sourcecode")
        self.assertIn("https://github.com/abrokecube/ravenhelper-bot", source)
        self.assertEqual(await self.dispatch_joined("?github"), source)
        self.assertEqual(await self.dispatch_joined("?source"), source)

    async def test_commands_do_not_answer_on_bang(self):
        self.assertEqual(await self.dispatch("!materials"), [])
        self.assertEqual(await self.dispatch("!skills"), [])
        self.assertEqual(await self.dispatch("!islands"), [])


class HelperRavenInfoTests(HelperCogCase):
    cog_classes = (HelperRavenInfoCog,)

    async def test_multiplier_reports_the_event(self):
        out = await self.dispatch_joined("?multiplier")
        self.assertIn("Current global exp multiplier is 2.0×", out)
        self.assertIn("thanks to Double EXP!", out)
        self.assertIn("ending in", out)

    async def test_multiplier_alias_and_expired_event(self):
        self.assertEqual(
            await self.dispatch_joined("?mult"),
            await self.dispatch_joined("?multiplier"),
        )
        now = datetime.now(timezone.utc)
        self.rf.mult = ravenpy.ExpMult(
            startTime=iso(now - timedelta(hours=5)),
            endTime=iso(now - timedelta(hours=1)),
            multiplier=2.0,
            eventName="Old Event",
        )
        out = await self.dispatch_joined("?multiplier")
        self.assertEqual(out, "/me Current global exp multiplier is 1×.")

    async def test_ravenresponsetime_is_owner_only(self):
        set_env(self, OWNER_TWITCH_ID="4242")

        refused = await self.dispatch("?ravenresponsetime", user="viewer", user_id="1001")
        self.assertEqual(len(refused), 1)
        self.assertIn("Check failed", refused[0])
        self.assertEqual(self.rf.mult_requests, 0)

    async def test_ravenresponsetime_reports_latency(self):
        set_env(self, OWNER_TWITCH_ID="4242")
        replies = await self.dispatch("?ravenping", user="owner", user_id="4242")
        self.assertEqual(replies[0], "Testing for 4 seconds...")
        self.assertIn("Sent 10 requests to RavenNest.", replies[-1])
        self.assertIn("Min =", replies[-1])
        self.assertEqual(self.rf.mult_requests, 10)


if __name__ == "__main__":
    unittest.main()
