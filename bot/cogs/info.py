"""Info cog: town, player, and system queries.

Provides commands for querying towns, players, diagnostics and metrics.
"""

from __future__ import annotations

from typing import Dict, List

from utils.format_time import seconds_to_dhms, format_seconds, format_timedelta, TimeSize
from utils.is_twitch_username import is_twitch_username
from utils.bytes_to_human_readable import bytes_to_human_readable
from utils.filter_username import filter_username
from utils import (
    strutils, utils
)

from ..commands.cog import Cog
from ..commands.events import CommandEvent
from ..commands.decorators import command, parameter, cooldown
from ..commands.enums import BucketType, Prefixes
from ..commands.converters import Glob, RFChannelConverter, TwitchUsername, RFSkill, Choice

from ..prometheus import get_prometheus_instant, get_prometheus_series

from ..ravenfallmanager import RFChannelManager
from ..models import Village, GameSession, GameMultiplier, parse_boost
from .. import braille
from ..ravenfall import Character, Skills

from ..ravenfallchannel import RFChannel
from ..streamquests import format_quest_list
from ..message_templates import RavenBotTemplates
from ..middleman import send_to_server
from ..models import Player
import re

import ravenpy

from datetime import timezone, timedelta, datetime
import psutil
import asyncio
import time
from collections import defaultdict

from numerize.numerize import numerize


class InfoCog(Cog):
    """Cog exposing informational queries about towns, players and system status.

    Commands include character lookup, uptime, system diagnostics and metrics.
    """

    help_doc = """
    Read-only queries for towns, active events, player stats, and bot/game health.

    - **Town & event info:** `!towns` lists all active towns, `!event` shows the current event, `!eventcount` shows monthly dungeon/raid completions (UTC), `!streamquests` lists today's stream quest options and active quest, and `!mult` shows the global EXP multiplier.
    - **Player lookups:** `!character` inspects a player's levels and training, `!exprate` reports EXP/hour, `!highest_` finds top player(s) in a skill, and `!playerlist` lists players in a town with optional glob filtering, sorting, and grouping.
    """
    @command(name="towns")
    async def towns(self, ctx: CommandEvent):
        """Show active Ravenfall towns and their current boosts."""
        out_str = []
        for idx, channel in enumerate(self.global_context.ravenfall_manager.channels):
            village: Village = await channel.get_query('select * from village')
            if not isinstance(village, dict):
                continue
            boost = parse_boost(village['boost'])
            if boost is not None:
                boost_stat, boost_value = boost
                asdf = f"Town #{idx+1}: @{channel.channel_name} - {boost_stat} {int(round(boost_value))}%"
            else:
                asdf = f"Town #{idx+1}: @{channel.channel_name} - No boost"
            if channel.custom_town_msg:
                asdf += f" {channel.custom_town_msg}"
            out_str.append(asdf)
        out_str.append("Other Ravenfall towns - https://www.ravenfall.stream/towns")
        await ctx.message.reply(' ✦ '.join(out_str))

    @command(name="streamquests", aliases=["squests", "stream quests", "quests"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @cooldown(1, 10, [BucketType.CHANNEL])
    async def streamquests(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Show today's available stream quests and the active quest.

        Args:
            channel: Ravenfall channel to check.
        """
        quests = await channel.read_stream_quests()
        if quests is None:
            await ctx.message.reply("The game didn't answer. Try again in a bit.")
            return
        await ctx.message.reply(format_quest_list(*quests))

    @command(name="event")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def event(self, ctx: CommandEvent, channel: RFChannel = 'this'):
        """Show the current town event for a channel.

        Args:
            channel: Ravenfall channel to check.
        """
        await ctx.message.reply(channel.event_text)

    @command(name="eventcount", aliases=["eventstats", "monthlyevents"])
    @parameter("all_", display_name="all", aliases=["a"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @cooldown(1, 10, [BucketType.CHANNEL])
    async def eventcount(self, ctx: CommandEvent, *, channel: RFChannel = 'this', all_: bool = False):
        """Show dungeons and raids finished this month (UTC).

        Queries Prometheus metrics since the start of the current UTC month.

        Args:
            channel: Ravenfall channel to check.
            all_: Show counts across all managed channels.
        """
        now = datetime.now(timezone.utc)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        seconds = max(1, int((now - month_start).total_seconds()))
        month_year = f"{now.strftime('%b')}. {now.year}"

        async def counts_by_session(metric: str) -> Dict[str, int]:
            result = await get_prometheus_instant(
                f"sum by (session) (increase({metric}[{seconds}s]))"
            )
            counts = {}
            for item in result or []:
                value = float(item['value'][1])
                if value == value:  # skip NaN
                    counts[item['metric'].get('session', '')] = int(round(value))
            return counts

        try:
            dungeons, raids = await asyncio.gather(
                counts_by_session("rf_dungeons_total"),
                counts_by_session("rf_raid_total"),
            )
        except Exception:
            await ctx.message.reply("Could not get data")
            return

        def describe(name: str) -> str:
            return f"{utils.pl(dungeons.get(name, 0), 'dungeon')}, {utils.pl(raids.get(name, 0), 'raid')}"

        if all_:
            names = [c.channel_name for c in self.global_context.ravenfall_manager.channels]
            out_str = [f"{name} - {describe(name)}" for name in dict.fromkeys(names)]
            await ctx.message.reply(f"Events finished in {month_year}: {' • '.join(out_str)}")
        else:
            await ctx.message.reply(
                f"@{channel.channel_name} has finished {describe(channel.channel_name)} in {month_year}"
            )

    @command(name="uptime", prefixes=Prefixes.BOTH)
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def uptime(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Show how long the Ravenfall session and the bot process have been running.

        Args:
            channel: Ravenfall channel to check.
        """
        session: GameSession = await channel.get_query('select * from session')
        started_at = getattr(self.global_context, "started_at", None) or datetime.now()
        bot_uptime = format_seconds(
            (datetime.now() - started_at).total_seconds(),
            TimeSize.SMALL_SPACES,
            max_terms=2,
            include_zero=False,
        )
        if not isinstance(session, dict):
            await ctx.message.reply(f"Ravenfall is offline · Bot uptime: {bot_uptime}")
            return
        ravenfall_uptime = format_seconds(
            session['secondssincestart'],
            TimeSize.SMALL_SPACES,
            max_terms=2,
            include_zero=False,
        )
        await ctx.message.reply(
            f"Ravenfall uptime: {ravenfall_uptime} · Bot uptime: {bot_uptime}"
        )
    
    @command(name="system")
    async def system(self, ctx: CommandEvent):
        """Show host system diagnostics (CPU, RAM, battery, and uptime)."""
        cpu_usage = await asyncio.to_thread(psutil.cpu_percent, 1)
        cpu_freq = psutil.cpu_freq().current
        ram = psutil.virtual_memory()
        ram_usage = ram.used
        ram_total = ram.total
        battery = psutil.sensors_battery()
        battery_text = ""
        if battery:
            battery_percent = battery.percent
            battery_plugged = "Charging" if battery.power_plugged else "Not charging"
            battery_time_left = format_seconds(battery.secsleft)
            battery_text = f"Battery: {battery_percent}%, {battery_plugged} ({battery_time_left} left)"
        uptime = time.time() - psutil.boot_time()
        await ctx.message.reply(strutils.strjoin(
            " – ", 
            f"CPU: {cpu_usage/100:.1%}, {cpu_freq:.0f} MHz",
            f"RAM: {bytes_to_human_readable(ram_usage)}/{bytes_to_human_readable(ram_total)}",
            battery_text,
            f"Uptime: {seconds_to_dhms(uptime)}"
        ))

    @command(name="rfram")
    @parameter("all_", display_name="all", aliases=["a"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def rfram(self, ctx: CommandEvent, *, channel: RFChannel = 'this', all_: bool = False):
        """Show Ravenfall RAM usage and recent memory trend.

        Displays a 10-minute memory graph and 3-minute change rate for one
        channel, or a summary across all channels when --all is set.

        Args:
            channel: Ravenfall channel to check.
            all_: Show a summary for all channels instead of one graph.
        """
        processes: Dict[str, List[float]] = {}
        working_set = await get_prometheus_instant("windows_process_working_set_private_bytes{process='Ravenfall'}")
        change_over_time = await get_prometheus_instant("deriv(windows_process_working_set_private_bytes{process='Ravenfall'}[3m])")
        working_set_series = await get_prometheus_series("windows_process_working_set_private_bytes{process='Ravenfall'}", 60*10)
        box_pids = await self.global_context.ravenfall_manager.list_box_pids()
        for metric in working_set:
            m = metric['metric']
            name = m['process_id']
            processes[name] = [int(metric['value'][1])]
        for metric in change_over_time:
            m = metric['metric']
            name = m['process_id']
            if name in processes:
                processes[name].append(float(metric['value'][1]))
        for metric in working_set_series:
            m = metric['metric']
            name = m['process_id']
            data_pairs = [(x[0], float(x[1])) for x in metric['values']]
            if name in processes:
                processes[name].append(data_pairs)
        processes_named: Dict[str, List[float]] = {}
        for name, pids in box_pids.items():
            for pid in pids:
                if pid in processes:
                    processes_named[name] = processes[pid]
                    break
        if (not processes_named) if all_ else (channel.channel_name not in processes_named):
            await ctx.message.reply("Could not get data")
            return
        out_str = []
        if all_:
            for name, (bytes_used, change, series) in processes_named.items():
                s = "+"
                if change < 0:
                    s = ''
                out_str.append(
                    f"{name} - {bytes_to_human_readable(bytes_used)} ({s}{bytes_to_human_readable(change)}/s)"
                )
            await ctx.message.reply(f"Ravenfall ram usage: {' • '.join(out_str)} | Showing change over 3 minutes")
        else:
            bytes_used, change, series = processes_named[channel.channel_name]
            graph = braille.simple_line_graph(
                series, max_gap=30, width=26, fill_type=1, hard_min_val=1
            )
            await ctx.message.reply(
                f"[{graph}] Ravenfall is using {bytes_to_human_readable(bytes_used)} of memory; "
                f"changed by {bytes_to_human_readable(change)}/s over 3 mins. (Graph: 10 minutes)"
            )

    @command(
        name="exprate", 
        aliases=["expirate"]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def exprate(self, ctx: CommandEvent, target_user: TwitchUsername = None, *, channel: RFChannel = 'this'):
        """Show a player's experience gain rate and 10-minute graph.

        Args:
            target_user: Twitch username to check (defaults to the caller).
            channel: Ravenfall channel to check.
        """
        if not target_user:
            target_user = ctx.message.author_login        
        query = "sum(rate(rf_player_stat_experience_total{player_name=\"%s\",session=\"%s\",stat!=\"health\"}[30s]))" % (target_user, channel.channel_name)
        data = await get_prometheus_series(query, 10*60)
        if len(data) == 0:
            await ctx.message.reply("No data recorded. Your character may not be in this town right now.")
            return
        data_pairs = [(x[0], float(x[1])) for x in data[0]['values']]
        graph = braille.simple_line_graph(
            data_pairs, max_gap=30, width=26, min_val=1, fill_type=1
        )
        await ctx.message.reply(
            f"[{graph}] Earning {data_pairs[-1][1]*60*60:,.0f} exp/h (graph: last 10 minutes)"
        )

    @command(
        name="character", 
        aliases=["char", "show"]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def character(self, ctx: CommandEvent, target_user: TwitchUsername = None, *, channel: RFChannel = 'this'):
        """Show a player's character status, training stats, and EXP rate.

        When invoked as 'show' with a username, also asks RavenBot to move
        the in-game camera to that player (moderators only).

        Args:
            target_user: Twitch username to check (defaults to the caller).
            channel: Ravenfall channel to check.
        """
        if not target_user:
            target_user = ctx.message.author_login        
        elif ctx.invoked_with.lower() == "show":
            # RavenBot only moves the camera to another player for moderators.
            await send_to_server(channel.middleman_connection_id, RavenBotTemplates.observe(
                username=target_user, sender=await channel.get_sender_data(target_user.lower())
            ))

        player_info = await channel.get_player(target_user)
        if not (isinstance(player_info, dict) and player_info):
            return
        await self._character_status(ctx, channel, target_user, player_info)

    async def _scale_player(self, ctx: CommandEvent, target_user: TwitchUsername | None, channel: RFChannel, scale: float):
        if not target_user:
            target_user = ctx.message.author_login
        player_info = await channel.get_player(target_user)
        if not (isinstance(player_info, dict) and player_info):
            await ctx.message.reply(f"{target_user} is not in {channel.channel_name}'s town.")
            return
        # RavenBot only scales another player for the broadcaster or a moderator;
        # the game scales whoever is the sender, so the target goes there.
        await send_to_server(channel.middleman_connection_id, RavenBotTemplates.set_player_scale(
            target_user, scale, sender=await channel.get_sender_data(target_user.lower())
        ))

    @command(name="big", aliases=["giant"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def big(self, ctx: CommandEvent, target_user: TwitchUsername = None, *, channel: RFChannel = 'this'):
        """Make a player's character big, like RavenBot's !big.

        Args:
            target_user: Twitch username to grow (defaults to the caller).
            channel: Ravenfall channel the player is in.
        """
        await self._scale_player(ctx, target_user, channel, 3.0)

    @command(name="small", aliases=["tiny"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def small(self, ctx: CommandEvent, target_user: TwitchUsername = None, *, channel: RFChannel = 'this'):
        """Make a player's character small, like RavenBot's !small.

        Args:
            target_user: Twitch username to shrink (defaults to the caller).
            channel: Ravenfall channel the player is in.
        """
        await self._scale_player(ctx, target_user, channel, 0.25)

    async def _character_status(self, ctx: CommandEvent, channel: RFChannel, target_user: str, player_info: dict):
        char = Character(player_info)
        ferry_info = await channel.get_query("select * from ferry")

        where = ""
        if char.in_raid:
            where = "in a raid"
        if char.in_arena:
            where = "in the arena"
        if char.in_duel:
            where = "in a duel"
        if char.in_dungeon:
            where = "in a dungeon"
        if char.in_tower:
            where = "in the tower"
        if char.in_onsen:
            where = "in the onsen"

        index_and_combat_level = f"(Lv{char.combat_level})"

        what = ""
        if char.training in (Skills.Attack, Skills.Defense, Skills.Strength, Skills.Health, Skills.Magic, Skills.Ranged):
            what = f"training {char.training.name.lower()}"
        elif char.training in ravenpy.resource_skills:
            if char.target_item:
                what = f"{char.training.name.lower()} {char.target_item.item.name.lower()}"
            else:
                what = f"{char.training.name.lower()}"
        elif char.training == Skills.Alchemy:
            what = f"training alchemy"
        elif char.training == Skills.Sailing:
            pass
        elif char.training is None:
            pass
        else:
            what = f"{char.training.name.lower()}"

        if char.in_onsen:
            what = "resting"

        target_item = ""
        if char.target_item and what and not char.in_onsen:
            target_item = f"{char.target_item.amount}× {char.target_item.item.name}"

        where_island = ""
        if char.island == ravenpy.Islands.War:
            where_island = "in a raid war"
        elif char.island:
            where_island = f"at {char.island.name.capitalize()}"
        elif not (char.in_raid or char.in_dungeon or char.in_tower):
            where_island = "sailing the seas"
            
        rested = ""
        if char.rested_time.total_seconds() > 0:
            s = TimeSize.SMALL_SPACES 
            rested = f"with {format_seconds(char.rested_time.total_seconds(),s)} of rest time"

        captain = ""
        ferry_captain = (ferry_info or {}).get('captain') or {}
        if ferry_captain.get('name') == char.user_name:
            captain = "as the ship captain"
            
        stats = []
        if not char.in_onsen:
            for char_stat in char.training_stats:
                skill_name = char_stat.skill.name.capitalize()
                stats.append(
                    f"{skill_name}: {char_stat.level} [+{char_stat.enchant_levels}] "\
                    f"({char_stat.level_exp/char_stat.total_exp_for_level:.1%}) "\
                    f"{char_stat.level_exp:,.0f}/{char_stat.total_exp_for_level:,.0f} EXP"
                )
        query = "sum(deriv(rf_player_stat_experience_total{player_name=\"%s\",session=\"%s\",stat!=\"health\"}[2m]))" % (target_user, channel.channel_name)
        data = await get_prometheus_series(query, 1)
        
        char_exp_per_h = 0.0
        has_exp_data = False
        if data:
            data_pairs = [(x[0], float(x[1])) for x in data[0]['values']]
            char_exp_per_h = data_pairs[-1][1]*60*60
            has_exp_data = True
            
        training_time_exp = timedelta(weeks=9999)
        if has_exp_data and char_exp_per_h > 0 and char.training:
            closest_stat = char.training_stats[0]
            exp_to_next_level = closest_stat.total_exp_for_level-closest_stat.level_exp
            training_time_exp = timedelta(seconds=(exp_to_next_level) / (char_exp_per_h/60/60))
            
        exp_per_hr = ""
        train_time = ""
        if has_exp_data:
            s = TimeSize.SMALL_SPACES
            train_time_format = format_timedelta(training_time_exp, s)
            if (char.island or char.in_tower) and not char.in_onsen:
                if training_time_exp.total_seconds() > 60*60*24*100:  # 99 days
                    train_time = f"Level in ∞"
                else:
                    train_time = f"Level in {train_time_format}"
            if (char.island or char.in_tower) and not char.in_onsen:
                exp_per_hr = f"{char_exp_per_h:,.0f} exp/hr"
            
        coins = f"{utils.pl(char.coins, 'coin')}"

        summary = utils.strjoin(
            " ", index_and_combat_level, "is", what, where, where_island, captain, rested
        )
        out_str = utils.strjoin(
            " – ", summary, target_item, utils.strjoin(', ', *stats), exp_per_hr, train_time, coins
        )
        user_name = f"{utils.unping(char.user_name)}"
        out_msgs = utils.strjoin(" ", user_name, out_str)
        if train_time:
            out_msgs = utils.strjoin('', out_msgs, f" | Training time is estimated")
        await ctx.message.reply(out_msgs)

    @command(
        name="mult", 
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def mult(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Show the current global EXP multiplier and remaining time.

        Args:
            channel: Ravenfall channel to check.
        """
        multiplier = await channel.get_query("select * from multiplier")
        mult = int(multiplier['multiplier'])
        if not isinstance(multiplier, dict):
            await ctx.message.reply("Ravenfall seems to be offline!")
            return
        if mult <= 1:
            await ctx.message.reply(
                f"Current global exp multiplier is {mult}×."
            )
        else:
            await ctx.message.reply(
                f"Current global exp multiplier is {mult}×, "
                f"ending in {format_seconds(multiplier['timeleft'], TimeSize.LONG)}, "
                f"thanks to {multiplier['eventname']}!"
            )
            
    @command(aliases=['h', 'top_', 't'])
    @parameter("skill", converter=RFSkill)
    @parameter("name_glob", aliases=['g', 'f', 'filter', 'glob'],  converter=Glob)
    @parameter("invert_glob", aliases=['invert_filter', 'if', 'ig'])
    @parameter("enchanted", aliases=["e"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def highest_(self, ctx: CommandEvent, skill: str, *, name_glob: re.Pattern = '*', invert_glob: bool = False, enchanted: bool = False, channel: RFChannel = 'this'):
        """Show the highest-level player(s) for a skill.

        Args:
            skill: Skill name to rank players by.
            name_glob: Wildcard pattern to filter player names.
            invert_glob: Exclude players matching the name filter instead.
            enchanted: Rank by enchanted level (maxlevel) instead of base level.
            channel: Ravenfall channel to check.
        """
        skill = skill.lower()
        players: List[Player] = await channel.get_query("select * from players")
        if not isinstance(players, list):
            await ctx.message.reply("Ravenfall seems to be offline!")
            return
        if not invert_glob:
            players = list(filter(lambda x : name_glob.match(x['name']), players))
        else:
            players = list(filter(lambda x : not bool(name_glob.match(x['name'])), players))
            
        if not players:
            await ctx.message.reply("No players!")
            return
        a = "level"
        if enchanted:
            a = "maxlevel"
        players.sort(key=lambda x : x["stats"][skill][a], reverse=True)
        
        top_level = players[0]["stats"][skill][a]
        top_players = []
        for player in players:
            if player["stats"][skill][a] == top_level:
                top_players.append(utils.unping(player["name"]))
            else:
                break
        
        if len(top_players) == 0 or top_level == 0:
            await ctx.message.reply(f"Nobody has trained {skill}!")
        elif len(top_players) == 1:
            await ctx.message.reply(f"{top_players[0]} has level {top_level} {skill}!")
        else:
            top_players.sort()
            joined = strutils.strjoin(", ", *top_players, before_end=" and ")
            await ctx.message.reply(f"{joined} have level {top_level} {skill}!")
    
    @command(name='playerlist', aliases=['player list', 'players'])
    @parameter("sort_by", aliases=['s'], converter=Choice({
        'name': ['n', 'username'],
        'combatlevel': ['cl', 'combat', 'level', 'lv'],
        'exprate': ['exp', 'xp', 'xprate', 'exph', 'rate'],
        'coins': ['coin', 'money', 'gold'],
        'resttime': ['rest', 'rested', 'rt'],
        'island': ['isl', 'location'],
        'training': ['skill', 'train'],
        'status': ['activity', 'where'],
        'none': [],
    }))
    @parameter("group_by", aliases=['g'], converter=Choice(['training', 'island', 'none']))
    @parameter("channel", aliases=["c"], converter=RFChannelConverter)
    @parameter("name_glob", aliases=['filter', 'f', "glob"],  converter=Glob)
    @parameter("invert_glob", aliases=['invert_filter', 'if', 'ig'])
    @cooldown(1, 10, BucketType.CHANNEL)
    async def player_list(self, ctx: CommandEvent, *, sort_by: str = "name", group_by: str = "none", name_glob: re.Pattern = "*", invert_glob: bool = False, channel: RFChannel = 'this'):
        """Upload a table of players in a channel with stats and EXP graphs.

        Args:
            sort_by: Field to sort players by.
            group_by: Field to group players by.
            name_glob: Wildcard pattern to filter player names.
            invert_glob: Exclude players matching the name filter instead.
            channel: Ravenfall channel to check.
        """
        tasks = [
            channel.get_query("select * from players"),
            channel.get_query("select * from multiplier"),
            channel.get_query("select * from village")
        ]
        players: List[Player]
        multiplier: GameMultiplier
        village: Village 
        players, multiplier, village = await asyncio.gather(*tasks)
        if any([x is None for x in [players, multiplier, village]]):
            await ctx.message.reply("Ravenfall seems to be offline!")
            return
        
        total_player_count = len(players)
        if not invert_glob:
            players = list(filter(lambda x : name_glob.match(x['name']), players))
        else:
            players = list(filter(lambda x : not bool(name_glob.match(x['name'])), players))
        filtered_player_count = len(players)
        if not players:
            await ctx.message.reply("No players!")
            return
        players_parsed = [Character(x) for x in players]
        
        username_to_id = {}
        id_to_username = {}
        char_ids = []
        for p in players_parsed:
            username_to_id[p.user_name] = p.id
            id_to_username[p.id] = p.user_name
            char_ids.append(p.id)
        query = "sum by (player_id) (rate(rf_player_stat_experience_total{player_id=~\"%s\",session=\"%s\",stat!=\"health\"}[30s]))" \
        % ("|".join(char_ids), channel.channel_name)
        char_exprate_series = await get_prometheus_series(query, 10*60)
        
        char_exprates = {}
        for series in char_exprate_series:
            char_exprates[id_to_username[series['metric']['player_id']]] = [[x, float(y)] for x, y in series['values']]
        
        def exp_rate(c: Character) -> float:
            series = char_exprates.get(c.user_name)
            return series[-1][1] if series else 0.0

        def status_rank(c: Character) -> int:
            # Same precedence as the STATUS column below: later checks win there.
            for rank, flag in enumerate((c.in_onsen, c.in_tower, c.in_dungeon, c.in_duel, c.in_arena, c.in_raid)):
                if flag:
                    return rank
            return 6

        def training_key(c: Character):
            if not c.training:
                return (1, "", 0)
            top_level = max((s.level for s in c.training_stats), default=0)
            return (0, c.training.name, -top_level)

        def island_key(c: Character):
            if c.island:
                return (0, c.island.value)
            if c.is_sailing:
                return (1, 0)
            if c.in_tower:
                return (2, 0)
            return (3, 0)

        match sort_by:
            case "name":
                players_parsed.sort(key=lambda x: x.user_name.lower())
            case "combatlevel":
                players_parsed.sort(key=lambda x: (-x.combat_level, x.user_name.lower()))
            case "exprate":
                players_parsed.sort(key=lambda x: (-exp_rate(x), x.user_name.lower()))
            case "coins":
                players_parsed.sort(key=lambda x: (-x.coins, x.user_name.lower()))
            case "resttime":
                players_parsed.sort(key=lambda x: (-x.rested_time.total_seconds(), x.user_name.lower()))
            case "island":
                players_parsed.sort(key=lambda x: (island_key(x), x.user_name.lower()))
            case "training":
                players_parsed.sort(key=lambda x: (training_key(x), x.user_name.lower()))
            case "status":
                players_parsed.sort(key=lambda x: (status_rank(x), x.user_name.lower()))
                
        players_grouped: Dict[str, List[Character]] = defaultdict(list)
        
        match group_by:
            case "training":
                for a in ["Attack", "Defense", "Strength", "Health", "Magic", "Ranged", "Woodcutting", "Fishing", "Mining", "Crafting", "Cooking", "Farming", "Slayer", "Sailing", "Healing", "Gathering", "Alchemy", "Taming", "Not training"]:
                    players_grouped[a] = []

                for p in players_parsed:
                    if p.training:
                        players_grouped[p.training.name].append(p)
                    else:
                        players_grouped["Not training"].append(p)
            case "island":
                for a in ["Home", "Away", "Ironhill", "Kyo", "Heim", "Atria", "Eldara", "Mangrove", "Ravebridge", "Sea", "War", "Tower", "In the tower", "Unknown"]:
                    players_grouped[a] = []
                for p in players_parsed:
                    if p.island == ravenpy.Islands.Sea:
                        players_grouped["Sea"].append(p)
                    elif p.island:
                        players_grouped[p.island.name].append(p)
                    elif p.in_tower:
                        players_grouped["In the tower"].append(p)
                    else:
                        players_grouped["Unknown"].append(p)                
            case _:
                players_grouped[""] = players_parsed
        
        out_str = []
        
        top_line = []
        top_line.append(f"Player info for {channel.channel_name} ")
        if total_player_count != filtered_player_count:
            top_line.append("(filtered) ")
        top_line.append(f"(as of {datetime.now(timezone.utc).strftime("%d %b %Y %H:%M:%S UTC")})")
        
        out_str.append(''.join(top_line))
        out_str.append("")
        mult = int(multiplier['multiplier'])
        if mult <= 1:
            out_str.append(f"Global multiplier: {mult}x.")
        else:
            out_str.append(
                f"Global multiplier: {mult} - "
                f"Ends in: {format_seconds(multiplier['timeleft'], TimeSize.LONG)} - "
                f"Event: {multiplier['eventname']}"
            )
        out_str.append(f"Boosts: {village['boost']}")
        out_str.append(f"Current event: {channel.event_text}")
        out_str.append("")
        
        char_actions = {}
        for char in players_parsed:
            action_symbol = " "
            is_event_island = char.island in (ravenpy.Islands.Mangrove, ravenpy.Islands.Ravebridge, ravenpy.Islands.War, ravenpy.Islands.Tower)
            training_skill_is_maxed = False
            training_skill_at_999 = False
            if char.training:
                if char.training in (Skills.All, Skills.Health):
                    t_skill = min(char.attack, char.defense, char.strength, key=lambda x: x.level)
                else:
                    t_skill = char.get_skill(char.training)
                training_skill_at_999 = t_skill.level >= 999
                training_skill_is_maxed = training_skill_at_999 and (t_skill.level_exp / t_skill.total_exp_for_level) > 0.99
            if training_skill_is_maxed:
                action_symbol = "-"
                
            rec_island = ""
            sailing_and_fishing = char.is_sailing and char.training == Skills.Fishing
            if char.training and not char.training == Skills.Sailing and not is_event_island and not char.in_duel and not sailing_and_fishing:
                # The tower pays the island's rate, so there is no island to advise.
                if not (char.in_raid or char.in_dungeon or char.in_tower):
                    if char.training in (Skills.All, Skills.Health):
                        skill = max(char.attack, char.defense, char.strength, key=lambda x: x.level)
                    else:
                        skill = char.get_skill(char.training)

                    is_training_combat = skill.skill in ravenpy.fighting_skills
                    recommended_island_min = ravenpy.get_island_for_level(skill.level)
                    recommended_island_max = recommended_island_min
                    if is_training_combat and skill.level < char.combat_level:
                        recommended_island_max = max(ravenpy.get_island_for_level(char.combat_level), recommended_island_min, key=lambda x: x.value)

                    if (not training_skill_at_999) and ((not char.island or char.island.value > recommended_island_max.value) or char.island.value < recommended_island_min.value):
                        rec_island = f"Sail to {recommended_island_max.name.capitalize()}"
                        action_symbol = "*"
            
            not_earning = ""
            if (not char.is_resting) \
                and (not char.is_sailing) \
                and (not is_event_island) \
                and (not any([y != 0 for x, y in char_exprates[char.user_name][-15:]])) \
                and not training_skill_is_maxed:
                not_earning = "Not earning exp"
                action_symbol = "x"
            
            char_actions[char.user_name] = (action_symbol, utils.strjoin(", ", not_earning, rec_island))

        out_str.append(utils.fill_whitespace(
            f"A "
            f"{"USER NAME".ljust(24)}  "
            f"{"C.LEVEL".rjust(7)}  "
            f"{"STATUS".ljust(7)}  "
            f"{"ISLAND".ljust(8)}  "
            f"{"RstTIME".ljust(7)}  "
            f"{"COINS".rjust(15)}  "
            f"{"XP RATE".rjust(17)} "
            f"GRAPH (10min) -- "
            f"TRAINING SKILL  ", 
            "-"
        ))
        

        first = True
        for group_name, items in players_grouped.items():
            if not items:
                continue
            if group_name:
                if first: 
                    out_str.append("")
                out_str.append(f"{group_name} ({len(items)}) --- -- -- - -")
            first = False
            for char in items:
                what = ""

                stats = []
                for char_stat in char.training_stats:
                    skill_name = char_stat.skill.name
                    enchant_levels = ""
                    if char_stat.enchant_levels > 0:
                        enchant_levels = f"[+{char_stat.enchant_levels}]"
                    stats.append(utils.strjoin(" ",*(
                        f"{skill_name} {char_stat.level}",
                        enchant_levels, 
                        f"({char_stat.level_exp/char_stat.total_exp_for_level:.1%})"
                    )))
                what = utils.strjoin(', ', *stats)

                where = ""
                if char.in_raid:
                    where = "raid"
                if char.in_arena:
                    where = "arena"
                if char.in_duel:
                    where = "duel"
                if char.in_dungeon:
                    where = "dungeon"
                if char.in_tower:
                    where = "tower"
                if char.in_onsen:
                    where = "resting"

                where_island = ""
                if char.island == ravenpy.Islands.Sea:
                    where_island = "Sea"
                elif char.island:
                    where_island = f"{char.island.name.capitalize()}"
                elif char.is_sailing:
                    where_island = "Sailing"
                    
                # Right-align the time; the +/- suffix keeps its own last column.
                rest_time = "0s".rjust(6) + " "
                if char.rested_time.total_seconds() > 0:
                    s = TimeSize.SMALL
                    rest_time = format_seconds(char.rested_time.total_seconds(),s,2).rjust(6)
                    if char.in_onsen:
                        rest_time += "+"
                    else:
                        rest_time += "-"
                        
                series = char_exprates[char.user_name]
                graph = braille.simple_line_graph(
                    series, max_gap=30, width=26, fill_type=1, hard_min_val=1, monospace=True
                )
                
                char_action = " "
                if char_actions[char.user_name]:
                    char_action, _ = char_actions[char.user_name]
                
                out_str.append(utils.fill_whitespace(
                    f"{char_action} "
                    f"{char.user_name.ljust(24)}  "
                    f"{str(char.combat_level).rjust(7)}  "
                    f"{where.ljust(7)}  "
                    f"{where_island.ljust(8)}  "
                    f"{rest_time.ljust(7)}  "
                    f"{f"{char.coins:,}".rjust(15)}  "
                    f"{f"{round(series[-1][1]):,} exp/h".rjust(17)} "
                    f"{graph} "
                    f"{what}  ", 
                    "."
                ))
            out_str.append("")    
        
        has_required_actions = False
        for _, a in char_actions.items():
            if a:
                has_required_actions = True
                break
        if has_required_actions:
            out_str.append("Required actions for characters:")    
            for char_name, (_, action) in char_actions.items():
                if not action:
                    continue
                out_str.append(utils.fill_whitespace(
                    f"{char_name.ljust(24)}  "
                    f"{action}",
                    "."
                ))
            out_str.append("")    
        
        if total_player_count == filtered_player_count:
            player_count_text = (
                f"{utils.pl2(total_player_count, "player", "players")} in {channel.channel_name}"
            )
            out_str.append(f"{utils.pl2(total_player_count, "player", "players")} total")
        else:
            player_count_text = (
                f"{filtered_player_count}/{total_player_count} "
                f"{utils.pl2(filtered_player_count, "player", "players", False)} "
                f"in {channel.channel_name}"
            )
            out_str.append(
                f"{filtered_player_count}/{total_player_count} "
                f"{utils.pl2(filtered_player_count, "player", "players", False)} total"
            )
        out_str.append("")    
        url = await utils.upload_to_bin("\n".join(out_str))
        await ctx.message.reply(
            f"{player_count_text}: {url}"
        )

