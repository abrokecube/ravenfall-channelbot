"""ravenhelper-bot's character commands, ported to this bot's command framework.

These are the RavenNest API versions of `character`, `recommend`, `inspect`,
`resources` and the other lookups the helper bot answered on `?`. They are
registered on the helper prefix only (`?`), so the town-query implementations
`!character`, `!items` and friends in the other cogs are untouched.

The message text and layout are the helper's. The only mechanical changes are
the command framework's (`ctx.message.send`, `ctx.message.author_id`) and the
utilities' new home in ``utils.helper_utils`` (see ``utils/charutils.py``). The
two long per-character builders live in ``character_format`` beside this file.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone, timedelta

import ravenpy

from utils import charutils, langstuff
from utils.helper_utils import (
    SplitQuery,
    SplitWildcard,
    TimeSize,
    format_seconds,
    format_timedelta,
    get_char_identifier,
    get_item_split_query,
    is_twitch_username,
    pl,
    split_arguments,
    strenclose,
    strextend,
    strjoin,
    strjoin_len,
    strjoin_list,
    strprefix,
    truncate_sentence,
    unping,
)

from ...commands.cog import Cog
from ...commands.decorators import command, parameter
from ...commands.events import CommandEvent
from ...commands.enums import Prefixes
from .character_format import (
    MAX_MSG_LENGTH,
    character_recommendation,
    character_summary,
)

skill_map = {
    "Attack": ravenpy.Skills.Attack,
    "atk": ravenpy.Skills.Attack,
    "att": ravenpy.Skills.Attack,

    "Defense": ravenpy.Skills.Defense,
    "def": ravenpy.Skills.Defense,

    "Strength": ravenpy.Skills.Strength,
    "str": ravenpy.Skills.Strength,

    "Health": ravenpy.Skills.Health,
    "hp": ravenpy.Skills.Health,

    "Woodcutting": ravenpy.Skills.Woodcutting,
    "wood": ravenpy.Skills.Woodcutting,
    "chop": ravenpy.Skills.Woodcutting,
    "wdc": ravenpy.Skills.Woodcutting,
    "chomp": ravenpy.Skills.Woodcutting,

    "Fishing": ravenpy.Skills.Fishing,
    "fish": ravenpy.Skills.Fishing,
    "fsh": ravenpy.Skills.Fishing,
    "fist": ravenpy.Skills.Fishing,

    "Mining": ravenpy.Skills.Mining,
    "mine": ravenpy.Skills.Mining,
    "min": ravenpy.Skills.Mining,
    "mining": ravenpy.Skills.Mining,

    "Crafting": ravenpy.Skills.Crafting,
    "craft": ravenpy.Skills.Crafting,

    "Cooking": ravenpy.Skills.Cooking,
    "cook": ravenpy.Skills.Cooking,
    "ckn": ravenpy.Skills.Cooking,

    "Farming": ravenpy.Skills.Farming,
    "farm": ravenpy.Skills.Farming,
    "fm": ravenpy.Skills.Farming,

    "Slayer": ravenpy.Skills.Slayer,
    "slay": ravenpy.Skills.Slayer,

    "Magic": ravenpy.Skills.Magic,

    "Ranged": ravenpy.Skills.Ranged,
    "range": ravenpy.Skills.Ranged,

    "Sailing": ravenpy.Skills.Sailing,
    "sail": ravenpy.Skills.Sailing,

    "Healing": ravenpy.Skills.Healing,
    "heal": ravenpy.Skills.Healing,

    "Gathering": ravenpy.Skills.Gathering,
    "gath": ravenpy.Skills.Gathering,

    "Alchemy": ravenpy.Skills.Alchemy,
    "brew": ravenpy.Skills.Alchemy,
    "alch": ravenpy.Skills.Alchemy,

    "Taming": ravenpy.Skills.Taming,
    "tame": ravenpy.Skills.Taming,

    "all": ravenpy.Skills.All,

    "level": 'level',
    "combat": 'combat',
    "resource": 'resource',
    "*": 'every',
    "allall": 'every',
    "every": 'every',
}


class HelperCharactersCog(Cog):
    """The ravenhelper-bot character lookups, on the `?` prefix."""

    default_dispatchers = Prefixes.HELPER

    help_doc = """
    Character lookups from the RavenNest API. Answer on `?`; the `!` versions
    in the other cogs query the running town instead.

    - **Characters:** `?character` shows training, location, rest time, stats and active effects.
    - **Advice:** `?recommend` suggests islands and gear, `?inspect` links each character's page.
    - **Where they are:** `?training`, `?where`, `?auto`, `?rested`, `?status` and `?desync`.
    - **Numbers:** `?stats` shows skill levels, `?items` counts inventory items, `?resources` adds up coins and stock.
    """

    @command(name="character", aliases=["char", "chars", "characters"])
    @parameter(
        "query",
        greedy=True,
        help="A character name, a user name, or both (in that order).",
    )
    async def character(self, ctx: CommandEvent, query: str = ''):
        """Get information about a user's characters.

        Supply a character name, a user name, or both (in that order) to get
        more information about another user's characters or a specific one.

        Args:
            query: Twitch username and/or character index or name.
        """
        args = query.split()
        result = await charutils.search_user_characters(self.g_ctx.ravennest, ctx, *args)
        if result is None:
            return
        user_chars = result.chars

        out_str = []
        is_single_char = len(user_chars) == 1
        for char in user_chars:
            out_str.append(character_summary(char, is_single_char))

        user_name = f"{unping(user_chars[0].user_name)}"
        out_msgs = strjoin_len(" ✦ ", MAX_MSG_LENGTH, user_name, *out_str)
        out_msgs = strextend(out_msgs, MAX_MSG_LENGTH, f" | Training time is estimated")
        for msg in out_msgs:
            await ctx.message.send(msg, me=True)

    @command(name="recommend", aliases=["rec"])
    @parameter("user", help="Twitch username. Defaults to you.")
    async def recommend(self, ctx: CommandEvent, user: str = ''):
        """Get recommendations for all characters.

        Args:
            user: Twitch username.
        """
        user_chars = await charutils.get_user_characters(self.g_ctx.ravennest, ctx, user)
        if user_chars is None:
            return

        has_armor_recs = False
        out_str = []
        for char in user_chars:
            char_recs, char_has_armor = character_recommendation(char)
            has_armor_recs = has_armor_recs or char_has_armor
            if char_recs:
                out_str.append(char_recs)
        if len(out_str) == 0:
            out_str.append(f"You're all good! Okay")

        if has_armor_recs:
            out_str[-1] += f" | {ctx.prefix}recsymbols if you're confused"
        await ctx.message.send(strjoin('', f'Recommendations for {unping(user_chars[0].user_name)} – ',
                                       strjoin(' ✦ ', *out_str)), me=True)

    @command(name="recsymbols")
    async def recsymbols(self, ctx: CommandEvent):
        """Explain the letters in `?recommend`'s armor line."""
        await ctx.message.send(
            "The letters represent different armor pieces: "
            "H for Helmet, C for Chest, and so on. "
            "Armor pieces are arranged in the following order: "
            "Helmet, Chest, Gloves, Leggings, Boots, and Shield "
            "(from head to feet, with Shield as an extra piece). "
            "An asterisk (*) indicates that the armor piece is in your inventory, "
            "while a dash (-) signifies that it is missing.", me=True)

    @command(name="inspect", aliases=["insp"])
    @parameter("user", help="Twitch username. Defaults to you.")
    async def inspect(self, ctx: CommandEvent, user: str = ''):
        """Get inspect URLs for all characters.

        Args:
            user: Twitch username.
        """
        user_chars = await charutils.get_user_characters(self.g_ctx.ravennest, ctx, user)
        if user_chars is None:
            return

        out_str = [f"Inspect links for {unping(user_chars[0].user_name)}"]
        for char in user_chars:
            index_and_combat_level = f"({char.character_index}, Lv{char.combat_level})"
            char_name = unping(truncate_sentence(char.identifier, 40))
            out_str.append(f"{char_name} {index_and_combat_level}: https://www.ravenfall.stream/inspect/{char.id}")
        if len(out_str) == 0:
            await ctx.message.send("This user has no characters.")
            return
        out = " • ".join(out_str)
        await ctx.message.send(out, me=True)

    @command(name="resources", aliases=["res", "coins", "coin"])
    @parameter("user", help="Twitch username. Defaults to you.")
    async def resources(self, ctx: CommandEvent, user: str = ''):
        """Get a user's coin amount and inventory value.

        Args:
            user: Twitch username.
        """
        user_chars = await charutils.get_user_characters(self.g_ctx.ravennest, ctx, user)
        if user_chars is None:
            return
        user_name = unping(user_chars[0].user_name)
        coin_amount = user_chars[0].coins
        worth_strings = []
        total_worth = coin_amount
        for char in user_chars:
            inventory_worth = 0
            for item in char.items:
                inventory_worth += item.item.sell_price * item.amount
            total_worth += inventory_worth
            worth_strings.append(
                f"{unping(truncate_sentence(char.name, 30))}: {pl(inventory_worth, 'coin')}"
            )
        await ctx.message.send(
            f"{user_name} has {pl(coin_amount, 'coin')} ✦ "
            f"Inventory worth: {strjoin(' • ', *worth_strings)} ✦ "
            f"Net worth: {pl(total_worth, 'coin')}", me=True
        )

    @command(name="training")
    @parameter("user", help="Twitch username. Defaults to you.")
    async def training(self, ctx: CommandEvent, user: str = ''):
        """Get a user's currently training skills.

        Args:
            user: Twitch username.
        """
        user_chars = await charutils.get_user_characters(self.g_ctx.ravennest, ctx, user)
        if user_chars is None:
            return
        user_name = unping(user_chars[0].user_name)

        char_trainings = [f"{get_char_identifier(x)} is training {x.training.name}" for x in user_chars]
        await ctx.message.send(
            f"{user_name} ✦ {strjoin(' – ', *char_trainings)}", me=True
        )

    @command(name="where", aliases=["island"])
    @parameter("user", help="Twitch username. Defaults to you.")
    async def where(self, ctx: CommandEvent, user: str = ''):
        """Get a user's current location.

        Args:
            user: Twitch username.
        """
        user_chars = await charutils.get_user_characters(self.g_ctx.ravennest, ctx, user)
        if user_chars is None:
            return
        user_name = unping(user_chars[0].user_name)

        char_trainings = []

        for char in user_chars:
            what = ""
            if char.in_onsen:
                what = "resting"

            where = ""
            if char.in_raid:
                where = "in a raid"
            if char.in_arena:
                where = "in the arena"
            if char.in_dungeon:
                where = "in a dungeon"
            if char.in_onsen:
                where = "in the onsen"

            entering_dungeon = ""
            if char.has_joined_dungeon and not char.in_dungeon:
                entering_dungeon = "entering the dungeon"

            where_island = ""
            if char.island:
                where_island = f"at {char.island.name.capitalize()}"
            elif char.destination == ravenpy.Islands.Ferry:
                where_island = f"on the ferry"
            else:
                where_island = "sailing the seas"

            captain = ""
            if char.is_captain:
                captain = "as the ship captain"

            destination = ""
            if char.waiting_for_ferry:
                destination = f"waiting for the ferry"

            summary = strjoin(
                " ", get_char_identifier(char), "is", what, where, entering_dungeon,
                where_island, captain, destination
            )
            char_trainings.append(summary)

        await ctx.message.send(
            f"{user_name} ✦ {strjoin(' – ', *char_trainings)}", me=True
        )

    @command(name="auto")
    @parameter("user", help="Twitch username. Defaults to you.")
    async def auto(self, ctx: CommandEvent, user: str = ''):
        """Get a user's auto dungeon/raid/rest status.

        Args:
            user: Twitch username.
        """
        user_chars = await charutils.get_user_characters(self.g_ctx.ravennest, ctx, user)
        if user_chars is None:
            return
        user_name = unping(user_chars[0].user_name)
        char_strs = []
        for char in user_chars:
            char_statuses = []
            if char.auto_join_dungeon_count == math.inf:
                char_statuses.append("dungeons")
            elif char.auto_join_dungeon_count > 0:
                char_statuses.append(f"{pl(char.auto_join_dungeon_count, 'dungeons')}")

            if char.auto_join_raid_count == math.inf:
                char_statuses.append("raids")
            elif char.auto_join_raid_count > 0:
                char_statuses.append(f"{pl(char.auto_join_raid_count, 'raids')}")

            if char.is_auto_resting and (char.auto_rest_start is not None):
                if char.auto_rest_start != 0 or char.auto_rest_target != 120:
                    char_statuses.append(
                        f"resting from {char.auto_rest_start} min to {char.auto_rest_target} min"
                    )
                else:
                    char_statuses.append("resting")
            if len(char_statuses) == 0:
                char_statuses.append("none")
            char_name = unping(truncate_sentence(char.name, 30))
            char_strs.append(
                f"{char_name}: {strjoin(', ', *char_statuses, before_end=' and ').capitalize()}"
            )
        await ctx.message.send(
            f"Auto status for {user_name} ✦ {strjoin(' • ', *char_strs)}", me=True
        )

    @command(name="status", aliases=["effects"])
    @parameter("user", help="Twitch username. Defaults to you.")
    async def status(self, ctx: CommandEvent, user: str = ''):
        """Get a user's active status effects.

        Args:
            user: Twitch username.
        """
        user_chars = await charutils.get_user_characters(self.g_ctx.ravennest, ctx, user)
        if user_chars is None:
            return
        user_name = unping(user_chars[0].user_name)
        char_strs = []
        for char in user_chars:
            char_statuses = []
            for status in char.status_effects:
                char_statuses.append(
                    f"{langstuff.status_effect_names[status.effect]} "
                    f"+{status.amount:.1%} for {format_seconds(status.time_left)}"
                )
            if len(char_statuses) == 0:
                char_statuses.append("No active effects")

            char_name = unping(truncate_sentence(char.name, 30))
            char_strs.append(
                f"{char_name}: {strjoin(', ', *char_statuses, before_end=' and ')}"
            )

        await ctx.message.send(
            f"Active status effects for {user_name} ✦ {strjoin(' • ', *char_strs)}", me=True
        )

    @command(name="rested")
    @parameter("user", help="Twitch username. Defaults to you.")
    async def rested(self, ctx: CommandEvent, user: str = ''):
        """Get a user's rested status.

        Args:
            user: Twitch username.
        """
        user_chars = await charutils.get_user_characters(self.g_ctx.ravennest, ctx, user)
        if user_chars is None:
            return
        user_name = unping(user_chars[0].user_name)
        char_strs = []
        for char in user_chars:
            is_rested = char.rested_time.total_seconds() > 0
            char_str = "Not rested."
            rest_time = format_timedelta(char.rested_time, TimeSize.MEDIUM_SPACES)
            if char.in_onsen:
                char_str = f"Currently resting with {rest_time} of time."
            elif is_rested:
                char_str = f"Rested with {rest_time} of time."
            if char.auto_rest_start is not None:
                char_str += " "
                if char.in_onsen:
                    leave_time = format_seconds(
                        (char.auto_rest_target-char.rested_time.total_seconds()/60)*60,
                        TimeSize.MEDIUM_SPACES
                    )
                    char_str += f"Leaving in {leave_time}."
                elif is_rested:
                    enter_time = format_seconds(
                        ((char.rested_time.total_seconds()/60)-char.auto_rest_start)*60,
                        TimeSize.MEDIUM_SPACES
                    )
                    char_str += f"Returning in {enter_time}."

            char_name = unping(truncate_sentence(char.name, 30))
            char_strs.append(
                f"{char_name}: {char_str}"
            )
        await ctx.message.send(
            f"Rested status for {user_name} ✦ {strjoin(' • ', *char_strs)}", me=True
        )

    @command(name="desync", aliases=["lastupdate", "lastupdated?"])
    @parameter("user", help="Twitch username. Defaults to you.")
    async def desync(self, ctx: CommandEvent, user: str = ''):
        """Get a user's desync (time since last updated).

        Args:
            user: Twitch username.
        """
        user_chars = await charutils.get_user_characters(self.g_ctx.ravennest, ctx, user)
        if user_chars is None:
            return
        user_name = unping(user_chars[0].user_name)
        char_strs = []
        now = datetime.now(timezone.utc)
        for char in user_chars:
            if char.estimated_level_time and char.exp_per_hour > 0:
                training_time_server = char.estimated_level_time - now
                closest_stat = char.training_stats[0]
                exp_to_next_level = closest_stat.total_exp_for_level - closest_stat.level_exp
                training_time_exp = timedelta(
                    seconds=(exp_to_next_level) / (char.exp_per_hour/60/60)
                )
                train_time_diff = (training_time_exp - training_time_server)
                desync_s = train_time_diff.total_seconds()
                char_str = f"{format_seconds(desync_s)}"
            else:
                char_str = f"Unknown"
                if char.is_resting:
                    char_str += " (resting)"
                elif not char.training:
                    char_str += " (not training)"
                elif char.training == ravenpy.Skills.Sailing:
                    char_str += " (sailing)"

            char_name = unping(truncate_sentence(char.name, 30))
            char_strs.append(
                f"{char_name}: {char_str}"
            )
        await ctx.message.send(
            f"Last update times for {user_name} ✦ {strjoin(' • ', *char_strs)}", me=True
        )

    @command(name="stats")
    @parameter(
        "query",
        greedy=True,
        help="A character name or index, then up to 10 skills.",
    )
    async def stats(self, ctx: CommandEvent, query: str = ''):
        """Get stats of a character.

        Args:
            query: Twitch username, then character index or name, then up to 10
                stats. You can also use 'level' for combat level, 'resource'
                for resource skills, 'combat' for combat skills, and 'every'
                for all skills.
        """
        args = query.split()
        result = await charutils.search_user_characters(
            self.g_ctx.ravennest, ctx, *args,
            author_chars_fallback=True,
            all_chars_fallback=True
        )
        if result is None:
            return
        user_chars = result.chars
        stat_query = SplitQuery(skill_map.keys())

        match_results = split_arguments(
            result.leftover_args,
            SplitWildcard(),
            stat_query,
            SplitWildcard(),
            stat_query,
            SplitWildcard(),
            stat_query,
            SplitWildcard(),
            stat_query,
            SplitWildcard(),
            stat_query,
            SplitWildcard(),
            stat_query,
            SplitWildcard(),
            stat_query,
            SplitWildcard(),
            stat_query,
            SplitWildcard(),
            stat_query,
            SplitWildcard(),
            stat_query,
        )
        skills_q_d = {}
        for thing in [x.text for x in match_results[1::2] if x.text]:
            skills_q_d[skill_map[thing]] = None

        skills = {}
        include_combat_lvl = False
        for thing in skills_q_d.keys():
            if isinstance(thing, ravenpy.Skills):
                if thing not in (ravenpy.Skills.All, ravenpy.Skills.Melee):
                    skills[thing] = None
                else:
                    skills[ravenpy.Skills.Attack] = None
                    skills[ravenpy.Skills.Defense] = None
                    skills[ravenpy.Skills.Strength] = None
                    skills[ravenpy.Skills.Health] = None
            elif thing == "level":
                include_combat_lvl = True
            elif thing == 'combat':
                for skill in ravenpy.fighting_skills:
                    if skill not in (ravenpy.Skills.All, ravenpy.Skills.Melee):
                        skills[skill] = None
            elif thing == 'resource':
                for skill in ravenpy.resource_skills:
                    skills[skill] = None
            elif thing == 'every':
                for skill in ravenpy.Skills:
                    if skill not in (ravenpy.Skills.All, ravenpy.Skills.Melee):
                        skills[skill] = None

        specified_skills = False
        if len(user_chars) == 1 and not skills:
            ...
        elif not skills and len(user_chars) > 1:
            char_names = [x.name for x in user_chars]
            await ctx.message.send(
                f"uuh Please specify a character name, index or skill. "
                f"(Characters: {strjoin(', ', *char_names, before_end=' and ')}.)"
            )
            return
        else:
            specified_skills = True

        if not skills:
            for skill in ravenpy.Skills:
                if skill not in (ravenpy.Skills.All, ravenpy.Skills.Melee):
                    skills[skill] = None

        stats_str = []
        totals = [0] * len(user_chars)
        for skill in skills.keys():
            single_stat_str = []
            for idx, character in enumerate(user_chars):
                stat = character.get_skill(skill)
                stat_percent = ''
                if stat.level_exp > 0:
                    if len(user_chars) == 1 and specified_skills:
                        stat_percent = f'({stat.level_exp/stat.total_exp_for_level:.1%}) {stat.level_exp:,.0f}/{stat.total_exp_for_level:,} exp'
                    else:
                        stat_percent = f'({stat.level_exp/stat.total_exp_for_level:.1%})'
                train_indicate = ''
                if skill in character.training_skills:
                    train_indicate = '■ '
                stat_string = strjoin(
                    ' ', f"{train_indicate}{stat.level}",
                    strenclose('[', ']', '', strprefix('+', stat.enchant_levels)),
                    stat_percent
                )
                single_stat_str.append(stat_string)
                totals[idx] += stat.level

            if len(skills) < 7:
                stat_name = stat.skill.name
            else:
                stat_name = langstuff.skill_contractions[stat.skill]
            out_stat_str = strjoin(
                ' ', stat_name,
                strjoin(', ', *single_stat_str)
            )
            if len(user_chars) == 1 and skill in character.training_skills:
                out_stat_str = out_stat_str.upper()
            stats_str.append(out_stat_str)

        total_levels = ''
        if not specified_skills:
            total_levels = f"Total: {', '.join([str(x) for x in totals])}"

        char_combat_levels = strjoin(', ', *[str(x.combat_level) for x in user_chars])
        combat_levels = ''
        if (not specified_skills) or include_combat_lvl:
            combat_levels = f"Combat level: {char_combat_levels}"

        char_names = strjoin(', ', *[unping(x.name) for x in user_chars], before_end=' and ')
        out_strings = strjoin_len(
            ' ✦ ', MAX_MSG_LENGTH,
            f"Stats for {unping(user_chars[0].user_name)}: {char_names}",
            combat_levels,
        )
        out_strings = strextend(
            out_strings, MAX_MSG_LENGTH,
            ' ✦ ', *strjoin_list(' - ', *stats_str),
        )
        if total_levels:
            out_strings = strextend(
                out_strings, MAX_MSG_LENGTH,
                ' ✦ ', total_levels
            )
        for text in out_strings:
            await ctx.message.send(text, me=True)

    @command(name="items", aliases=["charitem", "count"])
    @parameter(
        "query",
        greedy=True,
        help="A user name, then up to 10 item names.",
    )
    async def items(self, ctx: CommandEvent, query: str = ''):
        """Show how much of an item a user has.

        Args:
            query: Twitch username, then item name(s). Up to 10 item names
                will be accepted.
        """
        args = query.split()
        if not args:
            await ctx.message.send(f"uuh Please provide one or more item names")
            return
        args_filtered = list(args)
        user_q = ''
        if args_filtered[0][0] == '@' and is_twitch_username(args_filtered[0]):
            user_q = args_filtered.pop(0)
        item_query = get_item_split_query()
        item_query.match_threshold = 85
        result = split_arguments(
            args_filtered,
            SplitWildcard(),
            item_query,
            SplitWildcard(),
            item_query,
            SplitWildcard(),
            item_query,
            SplitWildcard(),
            item_query,
            SplitWildcard(),
            item_query,
            SplitWildcard(),
            item_query,
            SplitWildcard(),
            item_query,
            SplitWildcard(),
            item_query,
            SplitWildcard(),
            item_query,
            SplitWildcard(),
            item_query,
        )
        if not user_q:
            user_q = result[0].text
        if not result[1].text:
            out_msg = "uuh No valid item names were provided."
            item_strs = []
            for x in range(5):
                iresult, iscore = result[1].match_results[x]
                if iscore < 50:
                    break
                item_strs.append(iresult)
            if item_strs:
                out_msg = f"{out_msg} (Did you mean {', '.join(item_strs)}?)"
            await ctx.message.send(out_msg)
            return
        items_q = {}
        for thing in [x.text for x in result[1::2] if x.text]:
            items_q[thing] = None
        user_chars = await charutils.get_user_characters(self.g_ctx.ravennest, ctx, user_q)
        if user_chars is None:
            return

        user_char_names = [unping(x.name) for x in user_chars]
        items_str = []
        for item_name in items_q.keys():
            item_counts = []
            for char in user_chars:
                char_item = char.get_all_item(item_name)
                if char_item:
                    total_count = sum([x.amount for x in char_item])
                else:
                    total_count = 0
                item_counts.append(f"×{total_count}")
            items_str.append(f"{item_name}: {', '.join(item_counts)}")
        out_text = strjoin_len(
            '', MAX_MSG_LENGTH, f"Items for {unping(user_chars[0].user_name)}: ",
            strjoin(', ', *user_char_names, before_end=' and '),
            ' ✦ ', *strjoin_list(' • ', *items_str)
        )
        for thing in out_text:
            await ctx.message.send(thing, me=True)
