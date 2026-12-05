"""Text answers carried over from ravenhelper-bot's ``components/textresponses.py``.

Every command here is a fixed chat answer served on ``?``. Several aliases
(``?combat``, ``?mining``, ``?strength``, ``?skill``, ``?train``) also exist on
``!`` with other implementations; the two dispatchers keep separate names, so
they don't clash.
"""

from __future__ import annotations

from ...commands.cog import Cog
from ...commands.decorators import command
from ...commands.enums import Prefixes
from ...commands.events import CommandEvent

# (label, level note) for each equipment form. The bare `?materials` and any
# alias not listed here use the generic brick.
_GEAR_MATERIALS: dict[str, tuple[str, str]] = {
    "materials": ("🧱", ""),
    "weapon": ("[Weapon] ⚔️", "Requires 3-5 bars"),
    "weapons": ("[Weapon] ⚔️", "Requires 3-5 bars"),
    "sword": ("[1h Sword] ⚔️", "Requires 3 bars"),
    "1hsword": ("[1h Sword] ⚔️", "Requires 3 bars"),
    "1hswords": ("[1h Sword] ⚔️", "Requires 3 bars"),
    "2hsword": ("[2h Sword] ⚔️", "Requires 3 bars"),
    "2hswords": ("[2h Sword] ⚔️", "Requires 3 bars"),
    "katana": ("[Katana] 🥷", "Requires 5 bars"),
    "katanas": ("[Katana] 🥷", "Requires 5 bars"),
    "axe": ("[1h Axe] 🪓", "Requires 5 bars"),
    "axes": ("[1h Axe] 🪓", "Requires 5 bars"),
    "1haxe": ("[1h Axe] 🪓", "Requires 5 bars"),
    "1haxes": ("[1h Axe] 🪓", "Requires 5 bars"),
    "2haxe": ("[2h Axe] 🪓", "Requires 5 bars"),
    "2haxes": ("[2h Axe] 🪓", "Requires 5 bars"),
    "spear": ("[Spear] 🪡", "Requires 4 bars and 2 logs"),
    "spears": ("[Spear] 🪡", "Requires 4 bars and 2 logs"),
    "staff": ("[Staff] 🪄", "Requires 4 bars and 2 logs"),
    "staffs": ("[Staff] 🪄", "Requires 4 bars and 2 logs"),
    "staves": ("[Staff] 🪄", "Requires 4 bars and 2 logs"),
    "bow": ("[Bow] 🏹", "Requires 4 bars and 2 logs"),
    "bows": ("[Bow] 🏹", "Requires 4 bars and 2 logs"),
    "armor": ("[Armor set] 🛡️", "Full set requires 22 bars"),
    "chest": ("[Chest] 🛡️", "Requires 5 bars"),
    "chests": ("[Chest] 🛡️", "Requires 5 bars"),
    "leggings": ("[Leggings] 🛡️", "Requires 4 bars"),
    "boots": ("[Boots] 🛡️", "Requires 3 bars"),
    "glove": ("[Gloves] 🛡️", "Requires 3 bars"),
    "gloves": ("[Gloves] 🛡️", "Requires 3 bars"),
    "helmet": ("[Helmet] 🛡️", "Requires 3 bars"),
    "helmets": ("[Helmet] 🛡️", "Requires 3 bars"),
    "shield": ("[Shield] 🛡️", "Requires 4 bars"),
    "shields": ("[Shield] 🛡️", "Requires 4 bars"),
}

# The same forms for elder equipment (`?ematerials`, `?esword`, ...). A form
# missing from this table uses the generic "Elder 🧱", like the helper did.
_ELDER_MATERIALS: dict[str, tuple[str, str]] = {
    "weapon": ("[Weapon] ⚔️", "Requires 3-5 bars"),
    "weapons": ("[Weapon] ⚔️", "Requires 3-5 bars"),
    "sword": ("[Elder 1h Sword] ⚔️", "Requires 3 bars"),
    "1hsword": ("[Elder 1h Sword] ⚔️", "Requires 3 bars"),
    "1hswords": ("[Elder 1h Sword] ⚔️", "Requires 3 bars"),
    "2hsword": ("[Elder 2h Sword] ⚔️", "Requires 3 bars"),
    "2hswords": ("[Elder 2h Sword] ⚔️", "Requires 3 bars"),
    "katana": ("[Elder Katana] 🥷", "Requires 5 bars"),
    "katanas": ("[Elder Katana] 🥷", "Requires 5 bars"),
    "axe": ("[Elder 1h Axe] 🪓", "Requires 5 bars"),
    "axes": ("[Elder 1h Axe] 🪓", "Requires 5 bars"),
    "1haxe": ("[Elder 1h Axe] 🪓", "Requires 5 bars"),
    "1haxes": ("[Elder 1h Axe] 🪓", "Requires 5 bars"),
    "2haxe": ("[Elder 2h Axe] 🪓", "Requires 5 bars"),
    "2haxes": ("[Elder 2h Axe] 🪓", "Requires 5 bars"),
    "spear": ("[Elder Spear] 🪡", "Requires 4 bars and 2 logs"),
    "spears": ("[Elder Spear] 🪡", "Requires 4 bars and 2 logs"),
    "staff": ("[Elder Staff] 🪄", "Requires 4 bars and 2 logs"),
    "staffs": ("[Elder Staff] 🪄", "Requires 4 bars and 2 logs"),
    "staves": ("[Elder Staff] 🪄", "Requires 4 bars and 2 logs"),
    "bow": ("[Elder Bow] 🏹", "Requires 4 bars and 2 logs"),
    "bows": ("[Elder Bow] 🏹", "Requires 4 bars and 2 logs"),
    "armor": ("[Elder Armor set] 🛡️", "Full set requires 22 bars"),
    "chest": ("[Elder Chest] 🛡️", "Requires 5 bars"),
    "chests": ("[Elder Chest] 🛡️", "Requires 5 bars"),
    "leggings": ("[Elder Leggings] 🛡️", "Requires 4 bars"),
    "boots": ("[Elder Boots] 🛡️", "Requires 3 bars"),
    "glove": ("[Elder Gloves] 🛡️", "Requires 3 bars"),
    "gloves": ("[Elder Gloves] 🛡️", "Requires 3 bars"),
    "helmet": ("[Elder Helmet] 🛡️", "Requires 3 bars"),
    "helmets": ("[Elder Helmet] 🛡️", "Requires 3 bars"),
    "shield": ("[Elder Shield] 🛡️", "Requires 4 bars"),
    "shields": ("[Elder Shield] 🛡️", "Requires 4 bars"),
}

# What `?otherskills` and its aliases point at when they suggest a list command.
_RESOURCE_LIST_HINTS = {
    "mining": "To see ore mining levels, use {prefix}ore",
    "gathering": "To see item gathering levels, use {prefix}forage",
    "farming": "To see crop farming levels, use {prefix}crops",
    "fishing": "To see fish catching levels, use {prefix}fish",
    "woodcutting": "To see tree chopping levels, use {prefix}wood",
}


class HelperTextCog(Cog):
    """Fixed answers about materials, skills, islands and training."""

    default_dispatchers = Prefixes.HELPER

    help_doc = """
    Quick reference guides for equipment tiers, island level ranges, and how to train skills.

    - **Equipment tiers:** `?materials` lists equip levels for Bronze through Atlarus gear, and `?ematerials` covers Elder gear (level 500+). Invoke with a specific gear piece (e.g. `?sword`, `?2haxe`, `?shield`, `?armor`, `?esword`) to also see its bar/log crafting cost.
    - **Islands & skills:** `?islands` shows island level ranges, `?skills` lists all trainable skills by category, `?combatskills` (or a combat skill alias like `?attack`, `?magic`) explains combat island requirements, and `?otherskills` (or a skill alias like `?mining`, `?fishing`) shows training islands and points to the matching gathering table.
    - **Special skills:** `?sailing`, `?enchanting`, and `?slayer` explain how to train those skills.
    """

    @command(
        name="materials",
        aliases=[
            "weapon", "weapons",
            "sword", "1hsword", "1hswords",
            "2hsword", "2hswords",
            "katana", "katanas",
            "axe", "axes", "1haxe", "1haxes",
            "2haxe", "2haxes",
            "spear", "spears",
            "staff", "staffs", "staves",
            "bow", "bows",
            "armor", "chest", "chests",
            "leggings",
            "boots",
            "glove", "gloves",
            "helmet", "helmets",
            "shield", "shields",
        ],
    )
    async def materials(self, ctx: CommandEvent):
        """Show equip levels for Bronze through Atlarus equipment.

        Invoke with a gear piece alias (e.g. `?sword`, `?2haxe`, `?shield`,
        `?armor`) to also show its bar and log crafting cost.
        """
        msg_prefix, msg_postfix = _GEAR_MATERIALS.get(
            ctx.invoked_with.lower(), _GEAR_MATERIALS["materials"]
        )
        if msg_postfix:
            msg_postfix = f" | {msg_postfix}"
        await ctx.message.send(
            f"Minimum level to equip {msg_prefix} Bronze/Iron - 1 • Steel - 10 • Black - 20 • Mithril - 30 • "
            f"Adamantite - 50 • Rune - 70 • Dragon - 90 • Abraxas - 120 • "
            f"Phantom - 150 • Lionite/Lionsbane - 200 • Ethereum/Ether - 280 • Ancient - 340 • "
            f"Atlarus - 400{msg_postfix} | For elder equipment (level 500+), use {ctx.prefix}e{ctx.invoked_with}",
            me=True,
        )

    @command(
        name="ematerials",
        aliases=[
            "eweapon", "eweapons",
            "esword", "e1hsword", "e1hswords",
            "e2hsword", "e2hswords",
            "ekatana", "ekatanas",
            "eaxe", "eaxes", "e1haxe", "e1haxes",
            "e2haxe", "e2haxes",
            "espear", "espears",
            "estaff", "estaffs", "estaves",
            "ebow", "ebows",
            "earmor", "echest", "echests",
            "eleggings",
            "eboots",
            "eglove", "egloves",
            "ehelmet", "ehelmets",
            "eshield", "eshields",
        ],
    )
    async def ematerials(self, ctx: CommandEvent):
        """Show equip levels for Elder equipment (level 500–999).

        Invoke with an elder gear alias (e.g. `?esword`, `?e2haxe`, `?eshield`,
        `?earmor`) to also show its bar and log crafting cost.
        """
        msg_prefix, msg_postfix = _ELDER_MATERIALS.get(
            ctx.invoked_with.lower()[1:], ("Elder 🧱", "")
        )
        if msg_postfix:
            msg_postfix = f" | {msg_postfix}"
        await ctx.message.send(
            f"Minimum level to equip {msg_prefix} E.Bronze - 500 • E.Iron - 525 • "
            "E.Steel - 550 • E.\U000e0000Black - 600 • E.Mithril - 650 • E.Adamantite - 700 • E.Rune - 750 • "
            "E.Dragon - 800 • E.Abraxas - 825 • E.Phantom - 850 • E.Lionsbane - 875 • "
            f"E.Ether - 900 • E.Ancient - 950 • E.Atlarus - 999{msg_postfix}",
            me=True,
        )

    @command(aliases=["skill", "train"])
    async def skills(self, ctx: CommandEvent):
        """List all trainable Ravenfall skills grouped by category."""
        await ctx.message.send(
            "Skills you can train ✦ "
            "Combat skills: Health, Attack, Defense, Strength, Magic, Ranged, Healing ✦ "
            "Resource skills: Woodcutting, Farming, Fishing, Gathering, Mining ✦ "
            "Crafting skills: Crafting, Cooking, Alchemy ✦ "
            "Other: Sailing",
            me=True,
        )

    @command(name="islands", aliases=["destination", "destinations"])
    async def islands(self, ctx: CommandEvent):
        """List all Ravenfall islands and their recommended level ranges."""
        await ctx.message.send(
            "🏝️ Destinations: Home - 1-99 • Away - 50-150 • Ironhill - 100-300 • "
            "Kyo - 200-400 • Heim - 300-700 • Atria - 500-900 • Eldara - 700+",
            me=True,
        )

    @command(
        name="otherskills",
        aliases=[
            "mining", "crafting", "fishing", "woodcutting", "cooking", "farming",
            "gathering", "alchemy",
        ],
    )
    async def otherskills(self, ctx: CommandEvent):
        """Show island level ranges for training resource and crafting skills.

        Invoke with a skill alias (e.g. `?mining`, `?fishing`) to name that
        skill and see its gathering table command.
        """
        command = ctx.invoked_with.lower()
        hint = _RESOURCE_LIST_HINTS.get(command)
        postfix = f" | {hint.format(prefix=ctx.prefix)}" if hint else ""
        await ctx.message.send(
            f"🏝️ Islands and level ranges to train {command.title()}: "
            "Home - 1-99 • Away - 50-150 • Ironhill - 100-300 • "
            f"Kyo - 200-400 • Heim - 300-700 • Atria - 500-900 • Eldara - 700+{postfix}",
            me=True,
        )

    @command(
        name="combatskills",
        aliases=["combat", "attack", "atk", "defense", "strength", "magic", "ranged", "healing"],
    )
    async def combatskills(self, ctx: CommandEvent):
        """Show island level ranges and rules for training combat skills."""
        await ctx.message.send(
            "🏝️ You can train any combat skill if your Combat Level is within these ranges for each island: "
            "Home - 1-99 • Away - 50-150 • Ironhill - 100-300 • Kyo - 200-400 — "
            "For training on the following islands, the combat skill itself needs to meet the level requirement: "
            "Heim - 300-700 • Atria - 500-900 • Eldara - 700+",
            me=True,
        )

    @command()
    async def sailing(self, ctx: CommandEvent):
        """Explain how to train Sailing."""
        await ctx.message.send(
            "⛵ Train Sailing by sailing between islands or by sailing with no destination.",
            me=True,
        )

    @command()
    async def enchanting(self, ctx: CommandEvent):
        """Explain how to train Enchanting."""
        await ctx.message.send(
            "🔮 Enchanting is a clan skill, meaning the only requirement for enchanting is to be a part of a clan.",
            me=True,
        )

    @command()
    async def slayer(self, ctx: CommandEvent):
        """Explain how to train Slayer."""
        await ctx.message.send("⚔️ Train Slayer by joining Raids and Dungeons.", me=True)

    @command(aliases=["github", "source"])
    async def sourcecode(self, ctx: CommandEvent):
        """Link the ravenhelper-bot source repository on GitHub."""
        await ctx.message.send(
            "Source code on GitHub: https://github.com/abrokecube/ravenhelper-bot",
            me=True,
        )
