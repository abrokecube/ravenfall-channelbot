"""Pure formatting for the ported ravenhelper-bot character commands.

``bot/cogs/helper/characters.py`` keeps the commands; the two long per-character
builders that only compute text live here, so the cog stays readable. The text
and the arithmetic are the helper's, unchanged.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

import ravenpy
from numerize.numerize import numerize

from utils import langstuff
from utils.helper_utils import (
    TimeSize,
    format_seconds,
    format_timedelta,
    pl,
    rm_words,
    strenclose,
    strjoin,
    truncate_sentence,
    unping,
)

# The helper's per-message budget, kept so the split points match.
MAX_MSG_LENGTH = 485


def on_ferry(char: ravenpy.Character) -> bool:
    """Whether the character is aboard the ferry.

    RavenNest never stores its ``Ferry`` island: a player aboard the ferry has no
    island (``Sailing``, or ``Unknown`` when the API sends null), and their
    destination is the island the ferry takes them to, if any. ``Sea`` is a
    player out on their own boat, not the ferry.
    """
    return char.island in (ravenpy.Islands.Sailing, ravenpy.Islands.Unknown, ravenpy.Islands.Ferry)


def where_island_text(char: ravenpy.Character) -> str:
    """Where the character is: "at Kyo", "on the ferry to Heim", "out at sea"."""
    if char.island:
        return f"at {char.island.name.capitalize()}"
    if on_ferry(char):
        if char.destination:
            return f"on the ferry to {char.destination.name.capitalize()}"
        return "on the ferry"
    return "out at sea"


def character_summary(char: ravenpy.Character, is_single_char: bool) -> str:
    """One line describing a character for `?character`.

    With a single character the line carries more detail (exact exp, their stat
    list, status effects, clan); a fleet is summarised in a line each.
    """
    char_name = unping(truncate_sentence(char.name, 40))

    if char_name in ['1', '2', '3']:
        char_name = f"Character {char_name}"
    else:
        char_name = f"{char_name}"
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

    index_and_combat_level = f"({char.character_index}, Lv{char.combat_level})"

    what = ""
    if char.training in (ravenpy.Skills.Attack, ravenpy.Skills.Defense,
                         ravenpy.Skills.Strength, ravenpy.Skills.Health):
        what = f"training {char.training.name.lower()}"
    elif char.training in ravenpy.resource_skills:
        if char.target_item:
            what = f"{char.training.name.lower()} {char.target_item.item.name.lower()}"
        else:
            what = f"{char.training.name.lower()}"
    elif char.training == ravenpy.Skills.Alchemy:
        what = "training alchemy"
    elif char.training == ravenpy.Skills.Sailing:
        pass
    elif char.training is None:
        pass
    else:
        what = f"{char.training.name.lower()}"

    if char.in_onsen:
        what = "resting"
    if on_ferry(char):
        what = ""

    target_item = ""
    if char.target_item and what and not char.in_onsen:
        target_item = f"{char.target_item.amount}× {char.target_item.item.name}"

    where_island = where_island_text(char)

    rested = ""
    if char.rested_time.total_seconds() > 0:
        s = TimeSize.SMALL_SPACES if is_single_char else TimeSize.SMALL
        rested = f"with {format_seconds(char.rested_time.total_seconds(), s)} of rest time"

    captain = ""
    if char.is_captain:
        captain = "as the ship captain"

    destination = ""
    if char.waiting_for_ferry:
        destination = "waiting for the ferry"

    stats = []
    if not char.in_onsen:
        for char_stat in char.training_stats:
            skill_name = char_stat.skill.name.capitalize()
            if not is_single_char:
                skill_name = langstuff.skill_contractions[char_stat.skill]
                stats.append(
                    f"{skill_name}: {char_stat.level} [+{char_stat.enchant_levels}] "
                    f"({char_stat.level_exp/char_stat.total_exp_for_level:.1%})"
                )
            else:
                stats.append(
                    f"{skill_name}: {char_stat.level} [+{char_stat.enchant_levels}] "
                    f"({char_stat.level_exp/char_stat.total_exp_for_level:.1%}) "
                    f"{char_stat.level_exp:,.0f}/{char_stat.total_exp_for_level:,.0f} EXP"
                )
    combat_mult = 5
    train_time = ""
    now = datetime.now(timezone.utc)
    if char.estimated_level_time:
        train_end_time = char.estimated_level_time
    else:
        train_end_time = datetime(2000, 1, 1, tzinfo=timezone.utc)
    training_time_server = train_end_time - now
    if char.exp_per_hour > 0 and char.training:
        closest_stat = char.training_stats[0]
        exp_to_next_level = closest_stat.total_exp_for_level - closest_stat.level_exp
        training_time_exp = timedelta(
            seconds=(exp_to_next_level) / (char.exp_per_hour/60/60)
        )
    else:
        training_time_exp = timedelta(weeks=9999)
    s = TimeSize.SMALL_SPACES if is_single_char else TimeSize.SMALL
    train_time_diff = (training_time_exp - training_time_server)
    char_is_offline = train_time_diff.total_seconds() > 60*3  # 3 minutes
    if char.training in (ravenpy.Skills.Attack, ravenpy.Skills.Defense,
                         ravenpy.Skills.Strength) and not (char.in_raid or char.in_dungeon):
        training_time_exp /= combat_mult
        training_time_server /= combat_mult
    train_time_format = format_timedelta(training_time_exp, s)
    if char.island and not char.in_onsen:
        if char_is_offline:
            train_time = ""
        elif now < train_end_time:
            if training_time_server.total_seconds() > 60*60*24*100:  # 99 days
                train_time = "Level in ∞"
            else:
                train_time = f"Level in {train_time_format}"
            if (not is_single_char) and char.exp_per_hour == 0:
                train_time = ""
        else:
            train_time = "Level in ---"

    offline = "OFFLINE," if char_is_offline else ""

    exp_per_hr = ""
    if char.island and not char.in_onsen:
        if is_single_char:
            exp_per_hr = f"{char.exp_per_hour:,} exp/hr"
        else:
            exp_per_hr = f"{numerize(char.exp_per_hour, 2)} exp/hr"

    status_effects = ""
    if is_single_char:
        char_statuses = []
        for status in char.status_effects:
            char_statuses.append(
                f"{langstuff.status_effect_names_short[status.effect]} "
                f"+{status.amount:.1%} for {format_seconds(status.time_left)}"
            )
        status_effects = strjoin(', ', *char_statuses, before_end=' and ')
    elif len(char.status_effects) > 0:
        status_effects = f"{pl(len(char.status_effects), 'active status effect')}"

    clan = ""
    if is_single_char and char.clan:
        preposition = "at"
        clan_role = char.clan_role.role.name
        if char.clan.owner_id == char.id:
            clan_role = "Owner"
        if clan_role in ["Member", "Owner"]:
            preposition = "of"
        clan = f"{clan_role} {preposition} clan {char.clan.name}"

    summary = strjoin(
        " ", char_name, index_and_combat_level, "is", offline, what, where,
        entering_dungeon, where_island, captain, destination, rested
    )
    return strjoin(
        " – ", summary, target_item, strjoin(', ', *stats), exp_per_hr,
        train_time, status_effects, clan
    )


def character_recommendation(char: ravenpy.Character) -> tuple[str, bool]:
    """The `?recommend` advice for one character, and whether armor is in it.

    Returns ``("", False)`` when the character needs nothing. Armor pieces are
    shown as an initial per slot: ``*`` if the right piece is in the inventory,
    ``-`` if it is already equipped.
    """
    char_name = unping(truncate_sentence(char.name, 40))
    index_and_combat_level = f"({char.character_index}, Lv{char.combat_level})"
    has_armor_recs = False

    if char.training:
        training = f"[{char.training.name}]"
    else:
        training = "Not training!"

    rec_island = ""
    if char.training and not char.training == ravenpy.Skills.Sailing:
        if char.training in (ravenpy.Skills.All, ravenpy.Skills.Health):
            skill = max(char.attack, char.defense, char.strength, key=lambda x: x.level)
        else:
            skill = char.get_skill(char.training)

        # Recommend the island for the trained skill's level, never a higher
        # one for the combat level. A combat skill may stay on any island up
        # to the combat level's without being told to move.
        recommended_island = ravenpy.get_island_for_level(skill.level)
        highest_ok = recommended_island
        if skill.skill in ravenpy.fighting_skills and skill.level < char.combat_level:
            highest_ok = max(ravenpy.get_island_for_level(char.combat_level),
                             recommended_island, key=lambda x: x.value)

        if (not char.island or char.island.value > highest_ok.value
                or char.island.value < recommended_island.value):
            rec_island = f"Sail to {recommended_island.name.capitalize()}"

    short_rec_armor = []
    rec_armor = ""
    rec_armor_mat = ravenpy.get_material_for_level(char.defense.level)
    eq = char.equipment
    armors = [
        (eq.helmet, 'Helmet'),
        (eq.chest, 'Chest'),
        (eq.gloves, 'Gloves'),
        (eq.leggings, 'Leggings'),
        (eq.boots, 'Boots'),
    ]
    if not eq.weapon or eq.weapon.item.type in (
        ravenpy.ItemTypes.OneHandedSword, ravenpy.ItemTypes.OneHandedAxe
    ):
        armors.append((eq.shield, 'Shield'))
    for piece, short_l in armors:
        if (not piece) or piece.item.material != rec_armor_mat:
            in_inventory = char.get_item(f"{langstuff.material_names[rec_armor_mat]} {short_l}")
            if in_inventory:
                short_rec_armor.append("*")
            else:
                short_rec_armor.append(short_l[0])
            rec_armor = f"{langstuff.material_names[rec_armor_mat]} set"
        else:
            short_rec_armor.append("-")
    if rec_armor:
        rec_armor = strjoin(
            " ", rec_armor,
            strenclose("(", ")", "", strjoin('', *short_rec_armor))
        )
        has_armor_recs = True

    rec_weapon = ""
    if ravenpy.Skills.Health in (char.dungeon_combat_style, char.raid_combat_style) \
       or char.training in (ravenpy.Skills.All, ravenpy.Skills.Attack, ravenpy.Skills.Defense,
                            ravenpy.Skills.Strength, ravenpy.Skills.Health) \
       or eq.weapon:
        rec_weapon_mat = ravenpy.get_material_for_level(char.attack.level)
        inv_check = []
        if not eq.weapon:
            rec_weapon = f"{rec_weapon_mat.name} weapon"
            inv_check.append(f"{rec_weapon_mat.name} Sword")
            inv_check.append(f"{rec_weapon_mat.name} 2H Sword")
            inv_check.append(f"{rec_weapon_mat.name} Axe")
            inv_check.append(f"{rec_weapon_mat.name} 2H Axe")
        elif eq.weapon.item.material != rec_weapon_mat:
            rec_weapon = f"{langstuff.material_names[rec_weapon_mat]} {rm_words(eq.weapon.item.name, 1)}"
            inv_check.append(rec_weapon)

        for item_name in inv_check:
            if char.get_item(item_name):
                rec_weapon += "*"
                break

    rec_staff = ""
    if ravenpy.Skills.Healing in (char.dungeon_combat_style, char.raid_combat_style, char.training)\
       or ravenpy.Skills.Magic in (char.dungeon_combat_style, char.raid_combat_style, char.training)\
       or eq.staff:
        rec_mat = ravenpy.get_material_for_level(max(char.healing.level, char.magic.level))
        if (not eq.staff) or eq.staff.item.material != rec_mat:
            rec_staff = f"{langstuff.material_names[rec_mat]} staff"
            if char.get_item(f"{langstuff.material_names[rec_mat]} Staff"):
                rec_staff += "*"

    rec_bow = ""
    if ravenpy.Skills.Ranged in (char.dungeon_combat_style, char.raid_combat_style, char.training)\
       or eq.bow:
        rec_mat = ravenpy.get_material_for_level(char.ranged.level)
        if (not eq.bow) or eq.bow.item.material != rec_mat:
            rec_bow = f"{langstuff.material_names[rec_mat]} bow"
            if char.get_item(f"{langstuff.material_names[rec_mat]} Bow"):
                rec_bow += "*"

    char_recs = strjoin(' – ', rec_island, rec_armor, rec_weapon, rec_staff, rec_bow)
    if len(char_recs) == 0:
        return "", has_armor_recs
    return strjoin(' ', f"{char_name} {index_and_combat_level}:", training, '–', char_recs), has_armor_recs
