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

from ..chatplayer import GamePlayer, by_character, game_player, only_one_named, sender_for
from ..commands.cog import Cog
from ..commands.events import CommandEvent
from ..commands.decorators import command, parameter, cooldown
from ..commands.enums import BucketType, Prefixes
from ..commands.converters import Glob, RFChannelConverter, TwitchUsername, RFSkill, Choice, ChoiceList

from ..prometheus import get_prometheus_instant, get_prometheus_series

from ..ravenfallmanager import RFChannelManager
from ..models import Village, GameSession, GameMultiplier, RFChannelEvent, parse_boost
from .. import braille, eventinfo, playerlist, sitepush
from ..commands.exceptions import CommandError
from ..config import get_settings
from ..identity import chat_platform
from ..playerfeed import fetch_exp_series, fetch_tower
from ..ravenfall import Character, Skills

from ..ravenfallchannel import RFChannel
from ..streamquests import format_quest_list
from ..message_templates import RavenBotTemplates
from ..models import Player
import glob
import re

import ravenpy

from datetime import timezone, timedelta, datetime
import psutil
import asyncio
import time

from numerize.numerize import numerize


def _player_combat_level(player: Player) -> int:
    """Return a player's combat level from a `players` query row.

    Args:
        player: Row from `select * from players`.

    Returns:
        The player's combat level as an integer.
    """
    stats = player.get("stats")
    if isinstance(stats, dict):
        combat = stats.get("combatlevel")
        if isinstance(combat, dict):
            combat = combat.get("level")
        if isinstance(combat, (int, float)) and not isinstance(combat, bool):
            return int(combat)
    return Character(player).combat_level


async def _player_meant(ctx: CommandEvent, channel: RFChannel, target_user: str | None) -> GamePlayer | None:
    """The player a command is about where names aren't enough: from Kick chat, or in a Kick town.

    A name given there is the player's name in the game, as the game shows it. None when a
    Twitch login is the player's name, as it is between Twitch chat and a Twitch town.

    Raises:
        CommandError: They aren't in the town.
    """
    platform = chat_platform(ctx.message)
    if not by_character(channel, platform):
        return None
    if not target_user:
        return await game_player(channel, ctx.message.author_id, ctx.message.author_login, platform)
    players = await channel.get_players()
    if players is None:
        raise CommandError("The game isn't answering right now. Try again in a minute.")
    named = [p for p in players if str(p.get("name") or "").lower() == target_user.lower()]
    if not named:
        raise CommandError(f"{target_user} is not in {channel.channel_name}'s town.")
    if not only_one_named(players, target_user):
        raise CommandError(f"Two players in {channel.channel_name}'s town are called {target_user}.")
    return GamePlayer(named[0]["name"], str(named[0]["id"]).lower(), await sender_for(channel, named[0]))


class InfoCog(Cog):
    """Cog exposing informational queries about towns, players and system status.

    Commands include character lookup, uptime, system diagnostics and metrics.
    """

    help_doc = """
    Read-only queries for towns, active events, player stats, and bot/game health.

    - **Town & event info:** `!towns` lists all active towns, `!event` shows the current event, the tower climb and Ravebridge, `!eventcount` shows monthly dungeon/raid completions (UTC), `!streamquests` lists today's stream quest options, the active quest and the streamer's bounties, `!avgcombatlevel` shows a town's average combat level and gate rank, and `!mult` shows the global EXP multiplier.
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
        """Show today's available stream quests, the active quest, and the streamer's bounties.

        Args:
            channel: Ravenfall channel to check.
        """
        quests, bounties = await asyncio.gather(channel.read_stream_quests(), channel.read_bounties())
        if quests is None:
            await ctx.message.reply("The game didn't answer. Try again in a bit.")
            return
        await ctx.message.reply(format_quest_list(*quests, bounties=bounties or ()))

    @command(name="event")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def event(self, ctx: CommandEvent, channel: RFChannel = 'this'):
        """Show the current town event for a channel, the tower climb, Ravebridge, and the banana island's pirates and treasure hunt.

        Args:
            channel: Ravenfall channel to check.
        """
        extra = await channel.get_extra_event_texts()
        texts = [channel.event_text] if channel.event != RFChannelEvent.NONE or not extra else []
        await ctx.message.reply(" | ".join(texts + extra))

    @command(name="avgcombatlevel", aliases=["avgcombat", "avgcl", "gaterank"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def avgcombatlevel(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Show a town's average combat level and resulting gate rank.

        Args:
            channel: Ravenfall channel to check.
        """
        players: list[Player] | None = await channel.get_players()
        if players is None:
            await ctx.message.reply("Ravenfall seems to be offline!")
            return
        if not players:
            await ctx.message.reply(f"No players in {channel.channel_name}!")
            return

        levels = [_player_combat_level(player) for player in players]
        avg_level = max(1, sum(levels) // len(levels))
        own_rank = eventinfo.gate_rank_for_level(avg_level)

        tower = (
            await channel.get_tower()
            if getattr(channel, "has_new_query_tables", False)
            else None
        )
        cap_rank = eventinfo.tower_gate_rank_cap(tower)
        effective_rank, capped = eventinfo.gate_rank_capped(own_rank, cap_rank)

        if capped:
            rank_text = f"{effective_rank}-rank gate, capped by tower; {own_rank}-rank uncapped"
        else:
            rank_text = f"{effective_rank}-rank gate"

        await ctx.message.reply(
            f"Average combat level in {channel.channel_name}: {avg_level} ({rank_text})"
        )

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
            await ctx.message.reply(f"Ravenfall is offline • Bot uptime: {bot_uptime}")
            return
        ravenfall_uptime = format_seconds(
            session['secondssincestart'],
            TimeSize.SMALL_SPACES,
            max_terms=2,
            include_zero=False,
        )
        await ctx.message.reply(
            f"Ravenfall uptime: {ravenfall_uptime} • Bot uptime: {bot_uptime}"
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
            target_user: Player name to check (defaults to the caller).
            channel: Ravenfall channel to check.
        """
        if player := await _player_meant(ctx, channel, target_user):
            target_user = player.name  # the metrics have it as the game writes it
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
    @parameter("silent", aliases=["silent", "s"])
    async def character(self, ctx: CommandEvent, target_user: TwitchUsername = None, *, channel: RFChannel = 'this', silent: bool = False):
        """Show a player's character status, training stats, and EXP rate.

        When invoked as 'show' with a username, also asks RavenBot to move
        the in-game camera to that player (moderators only).

        Args:
            target_user: Player name to check (defaults to the caller).
            channel: Ravenfall channel to check.
            silent: Don't post the character status (with 'show', only move the camera).
        """
        player = await _player_meant(ctx, channel, target_user)
        if not target_user:
            target_user = player.name if player else ctx.message.author_login
        elif ctx.invoked_with.lower() == "show":
            # RavenBot only moves the camera to another player for moderators.
            await channel.link.send_to_game(RavenBotTemplates.observe(
                username=target_user,
                sender=player.sender if player else await channel.get_sender_data(target_user.lower()),
            ))

        if silent:
            return
        player_info = await channel.get_player(target_user)
        if not (isinstance(player_info, dict) and player_info):
            return
        await self._character_status(ctx, channel, target_user, player_info)

    async def _scale_player(self, ctx: CommandEvent, target_user: TwitchUsername | None, channel: RFChannel, scale: float):
        if player := await _player_meant(ctx, channel, target_user):
            await channel.link.send_to_game(
                RavenBotTemplates.set_player_scale(player.name, scale, sender=player.sender)
            )
            return
        if not target_user:
            target_user = ctx.message.author_login
        player_info = await channel.get_player(target_user)
        if not (isinstance(player_info, dict) and player_info):
            await ctx.message.reply(f"{target_user} is not in {channel.channel_name}'s town.")
            return
        # RavenBot only scales another player for the broadcaster or a moderator;
        # the game scales whoever is the sender, so the target goes there.
        await channel.link.send_to_game(RavenBotTemplates.set_player_scale(
            target_user, scale, sender=await channel.get_sender_data(target_user.lower())
        ))

    @command(name="big", aliases=["giant"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def big(self, ctx: CommandEvent, target_user: TwitchUsername = None, *, channel: RFChannel = 'this'):
        """Make a player's character big, like RavenBot's !big.

        Args:
            target_user: Player name to grow (defaults to the caller).
            channel: Ravenfall channel the player is in.
        """
        await self._scale_player(ctx, target_user, channel, 3.0)

    @command(name="small", aliases=["tiny"])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def small(self, ctx: CommandEvent, target_user: TwitchUsername = None, *, channel: RFChannel = 'this'):
        """Make a player's character small, like RavenBot's !small.

        Args:
            target_user: Player name to shrink (defaults to the caller).
            channel: Ravenfall channel the player is in.
        """
        await self._scale_player(ctx, target_user, channel, 0.25)

    async def _character_status(self, ctx: CommandEvent, channel: RFChannel, target_user: str, player_info: dict):
        char = Character(player_info)
        ferry_info = await channel.get_query("select * from ferry")

        where = char.place_text()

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
        elif where == "on Ravebridge":
            pass  # its island would say the same
        elif char.island:
            where_island = f"at {char.island.name.capitalize()}"
        elif not (char.in_raid or char.in_dungeon or char.in_tower or char.in_ravebridge):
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
            " – ", summary, target_item, utils.strjoin(', ', *stats), exp_per_hr, train_time,
            char.combat_text(), coins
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
        players: List[Player] | None = await channel.get_players()
        if players is None:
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
    @parameter("sort_by", aliases=['s'], converter=Choice(playerlist.SORT_CHOICES))
    @parameter("group_by", aliases=['g'], converter=Choice(playerlist.GROUP_CHOICES))
    @parameter("columns", aliases=['cols', 'col', 'show'], converter=ChoiceList(playerlist.COLUMN_CHOICES))
    @parameter("channel", aliases=["c"], converter=RFChannelConverter)
    @parameter("name_glob", aliases=['filter', 'f', "glob"])
    @parameter("invert_glob", aliases=['invert_filter', 'if', 'ig'])
    @parameter("paste", aliases=['text'])
    @cooldown(1, 10, BucketType.CHANNEL)
    async def player_list(self, ctx: CommandEvent, *, sort_by: str = "name", group_by: str = "none", columns: List[str] | None = None, name_glob: str = "*", invert_glob: bool = False, paste: bool = False, channel: RFChannel = 'this'):
        """Link the live table of the players in a channel, with stats and EXP graphs.

        Shows where each player is (the tower floor too), what they train, their EXP rate
        over the last 10 minutes, and, on games that have them, DPS and clan. Pet and
        title show when sorting by them or when picked with columns. The page updates
        every 15 seconds with sorting, filtering, grouping, custom columns, and pinned players.

        Args:
            sort_by: Field to sort players by (dps, damage and kills are for the session).
                Adds its column when it's hidden, unless columns is given.
            group_by: Field to group players by.
            columns: The columns to show after the user name, in this order, like
                columns=level,pet,graph. Only these show.
            name_glob: Wildcard pattern to filter player names.
            invert_glob: Exclude players matching the name filter instead.
            paste: Upload a fixed-width text paste instead of linking the live page.
            channel: Ravenfall channel to check.
        """
        settings = get_settings()
        if not paste and sitepush.enabled() and settings.site_public_url:
            url = f"{settings.site_link_base}/p/{channel.channel_name.lower()}"
            query = playerlist.page_query(
                sort_by=sort_by, group_by=group_by, columns=columns,
                name_glob=name_glob, invert_glob=invert_glob,
            )
            await ctx.message.reply(f"Players in {channel.channel_name}: {url}{'?' + query if query else ''}")
            return

        try:
            name_pattern = re.compile(glob.translate(name_glob))
        except Exception:
            await ctx.message.reply("Invalid name filter pattern.")
            return
        players: List[Player]
        multiplier: GameMultiplier
        village: Village
        players, multiplier, village = await asyncio.gather(
            channel.get_players(),
            channel.get_one_row("multiplier"),
            channel.get_one_row("village"),
        )
        if any(x is None for x in (players, multiplier, village)):
            await ctx.message.reply("Ravenfall seems to be offline!")
            return

        total_player_count = len(players)
        if not invert_glob:
            players = [x for x in players if name_pattern.match(x['name'])]
        else:
            players = [x for x in players if not name_pattern.match(x['name'])]
        if not players:
            await ctx.message.reply("No players!")
            return
        characters = [Character(x) for x in players]

        exp_series, tower = await asyncio.gather(
            fetch_exp_series(characters, channel.channel_name), fetch_tower(channel, characters),
        )

        text = playerlist.render_player_list(
            channel.channel_name,
            characters,
            exp_series,
            total_count=total_player_count,
            multiplier=multiplier,
            village=village,
            event_text=channel.event_text,
            tower=tower,
            sort_by=sort_by,
            group_by=group_by,
            columns=columns,
        )
        # A fixed-width table: wrapping would break its columns.
        url = await utils.upload_to_bin(text, wrap="off")
        if len(characters) == total_player_count:
            player_count_text = f"{utils.pl2(total_player_count, 'player', 'players')} in {channel.channel_name}"
        else:
            player_count_text = (
                f"{len(characters)}/{total_player_count} "
                f"{utils.pl2(len(characters), 'player', 'players', False)} in {channel.channel_name}"
            )
        await ctx.message.reply(f"{player_count_text}: {url}")

