import ravenpy
from .models import *
from datetime import datetime, timezone, timedelta
from typing import Dict, List
from ravenpy import Skills, Islands
import logging
from typing import Any, Mapping


# Configure logger for this module
logger = logging.getLogger(__name__)

class CharacterStat:
    def __init__(self, skill: ravenpy.Skills, data: PlayerStat):
        self.skill = skill
        self.level = data['level']
        self.level_exp = data['experience']
        self.total_exp_for_level = ravenpy.experience_for_level(self.level+1)
        # The level with its bonus (enchantments): floor(Level + Bonus) in the game.
        self.max_level = data['maxlevel']
        self.enchant_percent = data['maxlevel']/data['level']
        self.enchant_levels = data['maxlevel'] - data['level']

    def _add_enchant(self, percent):
        self.enchant_percent += percent
        self.enchant_levels = round(self.level * self.enchant_percent)

_NO_STAT: PlayerStat = {'level': 1, 'currentvalue': 1, 'maxlevel': 1, 'experience': 0.0}


def is_away(player: Mapping[str, Any]) -> bool:
    """Whether a `players` row is away from the islands: in a dungeon or the world tower.

    The game takes a player off their island for both (AwayPlace in the game).
    Since v0.9.8.3a the `away` column says so; before it, a player who is on no
    island and not on the ferry is in one of them.
    """
    if 'away' in player:
        return bool(player.get('away'))
    return not player.get('island') and not player.get('sailing')


def _num(value: Any, default: float = 0) -> float:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def _skill_or_none(name: str | None) -> Skills | None:
    if not name:
        return None
    skill = Skills.__members__.get(name) or Skills.__members__.get(name.capitalize())
    # The game reports "Melee" for "train all", but the underlying stat is Health.
    if skill == Skills.Melee:
        return Skills.All
    return skill

class Character:
    def __init__(self, data: Player):
        self._raw: Dict = data
        self.time_received = datetime.now(timezone.utc)
        self.id: str = data["id"]
        self.char_id: str = self.id
        self.user_name: str = data['name']
        self.coins: int = data['coins']
        
        self.attack = CharacterStat(Skills.Attack, data['stats']['attack'])
        self.defense = CharacterStat(Skills.Defense, data['stats']['defense'])
        self.strength = CharacterStat(Skills.Strength, data['stats']['strength'])
        self.health = CharacterStat(Skills.Health, data['stats']['health'])
        self.magic = CharacterStat(Skills.Magic, data['stats']['magic'])
        self.ranged = CharacterStat(Skills.Ranged, data['stats']['ranged'])
        self.woodcutting = CharacterStat(Skills.Woodcutting, data['stats']['woodcutting'])
        self.fishing = CharacterStat(Skills.Fishing, data['stats']['fishing'])
        self.mining = CharacterStat(Skills.Mining, data['stats']['mining'])
        self.crafting = CharacterStat(Skills.Crafting, data['stats']['crafting'])
        self.cooking = CharacterStat(Skills.Cooking, data['stats']['cooking'])
        self.farming = CharacterStat(Skills.Farming, data['stats']['farming'])
        self.slayer = CharacterStat(Skills.Slayer, data['stats']['slayer'])
        self.sailing = CharacterStat(Skills.Sailing, data['stats']['sailing'])
        self.healing = CharacterStat(Skills.Healing, data['stats']['healing'])
        self.gathering = CharacterStat(Skills.Gathering, data['stats']['gathering'])
        self.alchemy = CharacterStat(Skills.Alchemy, data['stats']['alchemy'])
        # Taming came with 0.9.7; older games have no such column.
        self.taming = CharacterStat(Skills.Taming, data['stats'].get('taming') or _NO_STAT)
        self.combat_level = int(((self.attack.level + self.defense.level + self.health.level + self.strength.level) / 4) + ((self.ranged.level + self.magic.level + self.healing.level) / 8))
        self.stats = [
            self.attack, self.defense, self.strength, self.health, self.magic,
            self.ranged, self.woodcutting, self.fishing, self.mining, self.crafting,
            self.cooking, self.farming, self.slayer, self.sailing, self.healing,
            self.gathering, self.alchemy, self.taming
        ]
        self._skill_dict = {
            Skills.Attack: self.attack,
            Skills.Defense: self.defense,
            Skills.Strength: self.strength,
            Skills.Health: self.health,
            Skills.Woodcutting: self.woodcutting,
            Skills.Fishing: self.fishing,
            Skills.Mining: self.mining,
            Skills.Crafting: self.crafting,
            Skills.Cooking: self.cooking,
            Skills.Farming: self.farming,
            Skills.Slayer: self.slayer,
            Skills.Magic: self.magic,
            Skills.Ranged: self.ranged,
            Skills.Sailing: self.sailing,
            Skills.Healing: self.healing,
            Skills.Gathering: self.gathering,
            Skills.Alchemy: self.alchemy,
            Skills.Taming: self.taming,
        }
        self.hp: int = data['stats']["health"]["currentvalue"]
        self.in_raid: bool = data['inraid']
        self.in_arena: bool = data['inarena']
        self.in_duel: bool = data.get('induel', False)
        self.in_dungeon: bool = data['indungeon']
        self.in_onsen: bool = data['resting']
        self.is_resting: bool = self.in_onsen
        self.is_sailing: bool = data['sailing']
        self.command_idle_time: float = data.get('commandidletime', 0.0)
        
        self.training: Skills | None = None
        self.island: Islands | None = None
        island_name = data.get('island') or ''
        if island_name:
            self.island = Islands.__members__.get(island_name) or Islands.__members__.get(island_name.capitalize())
        # In the world tower (0.9.7) or a dungeon: the game takes the player off their island.
        self.is_away: bool = is_away(data)
        # v0.9.8.3a has a column for each of these. Older games have none: the tower
        # is then guessed from being away and not in a dungeon.
        self.has_tower_columns: bool = 'intower' in data
        if self.has_tower_columns:
            self.in_tower: bool = bool(data.get('intower'))
            if data.get('away') == "Dungeon":
                self.in_dungeon = True
        else:
            self.in_tower = self.is_away and not self.in_dungeon
        self.in_tower_town: bool = bool(data.get('intowertown'))
        self.tower_floor: int = int(_num(data.get('towerfloor')))
        # v0.9.8.4a; older games have no part (0) or town name ("").
        self.tower_part: int = int(_num(data.get('towerpart')))
        # The part's number counted through the whole tower (0 off the floors).
        self.tower_step: int = int(_num(data.get('towerstep')))
        self.tower_town: str = data.get('towertown') or ''
        # The band of floors the tower town opens (0 outside a tower town).
        self.tower_town_band: int = int(_num(data.get('towertownfloor')))
        # v0.9.8.4a auto joins: raids and dungeons left to join (-1 always, 0 off),
        # and whether the tower and auto rest are on. Missing columns read as off.
        autojoin = data.get('autojoin') if isinstance(data.get('autojoin'), dict) else {}
        self.auto_raid: int = int(_num(autojoin.get('raid')))
        self.auto_dungeon: int = int(_num(autojoin.get('dungeon')))
        self.auto_tower: bool = autojoin.get('tower') is True
        self.auto_rest: bool = autojoin.get('rest') is True
        self.in_ravebridge: bool = bool(data.get('inravebridge'))
        self.title: str = data.get('title') or ''
        self.clan: str = data.get('clan') or ''

        pet = data.get('pet') if isinstance(data.get('pet'), dict) else {}
        self.pet_name: str = pet.get('name') or ''
        self.pet_species: str = pet.get('species') or ''
        self.pet_level: int = int(_num(pet.get('level')))
        self.pet_count: int = int(_num(data.get('pets')))

        combat = data.get('combat') if isinstance(data.get('combat'), dict) else {}
        self.has_combat_columns: bool = bool(combat)
        self.dps: float = float(_num(combat.get('dps')))
        self.hps: float = float(_num(combat.get('hps')))
        self.total_damage: int = int(_num(combat.get('totaldamage')))
        self.total_healing: int = int(_num(combat.get('totalhealing')))
        self.biggest_hit: int = int(_num(combat.get('biggesthit')))
        self.biggest_heal: int = int(_num(combat.get('biggestheal')))
        self.kills: int = int(_num(combat.get('kills')))

        self.rested_time = timedelta(seconds=int(data['restedtime']))
        self.target_item: ravenpy.CharacterItem | None = None
        training_name = data.get('training') or ''
        if training_name == "Fighting":
            task_arg = (data.get('taskargument') or '').capitalize()
            replace = ravenpy.fighting_replacements.get(task_arg)
            if replace:
                task_arg = replace
            self.training = _skill_or_none(task_arg)
        elif (not training_name) or training_name.lower() == "none":
            pass
        else:
            self.training = _skill_or_none(training_name)
            result = ravenpy.get_item(data['taskargument'])
            if result:
                target_item = result
                inv_item = ravenpy.CharacterItem(
                    itemId=target_item.id,
                    amount=0,
                    equipped=False,
                    soulbound=False,
                    enchantment=''
                )
                self.target_item = inv_item

        if not self.training:
            # Not on an island but not on the ferry either is a dungeon or the tower.
            if self.is_sailing:
                self.training = Skills.Sailing
                
        self.training_stats: List[CharacterStat] = []
        if self.training:
            if self.training in (Skills.All, Skills.Health):
                self.training_stats.extend([self.health, self.attack, self.defense, self.strength])
            else:
                self.training_stats.append(self.get_skill(self.training))
                if self.training in ravenpy.combat_skills:
                    self.training_stats.append(self.health)

            if self.in_raid or self.in_dungeon:
                self.training_stats.append(self.slayer)
        self.training_skills: List[Skills] = []
        for char_stat in self.training_stats:
            self.training_skills.append(char_stat.skill)
            
    def get_skill(self, skill: Skills):
        if skill in (Skills.Melee, Skills.All):
            skill = Skills.Health
        return self._skill_dict[skill]

    def place_text(self) -> str:
        """Where the character is away from the islands, for `!character`: "in a
        dungeon", "on tower floor 3", "in the tower town", "on Ravebridge", ... or ""."""
        if self.in_onsen:
            return "in the onsen"
        if self.in_tower:
            if self.in_tower_town:
                return f"in {self.tower_town}, the tower town" if self.tower_town else "in the tower town"
            if self.tower_floor and self.tower_part:
                return f"on tower floor {self.tower_floor:,}, part {self.tower_part:,}"
            if self.tower_floor:
                return f"on tower floor {self.tower_floor:,}"
            return "in the tower"
        if self.in_dungeon:
            return "in a dungeon"
        if self.in_duel:
            return "in a duel"
        if self.in_arena:
            return "in the arena"
        if self.in_raid:
            return "in a raid"
        if self.in_ravebridge:
            return "on Ravebridge"
        return ""

    def combat_text(self) -> str:
        """The v0.9.8.3a combat columns: "1,234 DPS • Session: 5.6M damage, 42 kills,
        biggest hit 3,400", or "" when the character hasn't fought this session."""
        if not self.has_combat_columns:
            return ""
        now = " • ".join(x for x in (
            f"{self.dps:,.0f} DPS" if self.dps >= 1 else "",
            f"{self.hps:,.0f} HPS" if self.hps >= 1 else "",
        ) if x)
        session = ", ".join(x for x in (
            f"{short_number(self.total_damage)} damage" if self.total_damage else "",
            f"{short_number(self.total_healing)} healed" if self.total_healing else "",
            f"{self.kills:,} {'kill' if self.kills == 1 else 'kills'}" if self.kills else "",
            f"biggest hit {self.biggest_hit:,}" if self.biggest_hit else "",
        ) if x)
        return " • ".join(x for x in (now, f"Session: {session}" if session else "") if x)


def short_number(value: float) -> str:
    """1,234 up to 9,999, then 12.3K, 4.56M, 7.89B."""
    if abs(value) < 10_000:
        return f"{value:,.0f}"
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        # 999,999 is 1M, not 1e+03K
        if abs(value) >= size * 0.9995:
            return f"{value / size:.3g}{suffix}"
    return f"{value:,.0f}"

