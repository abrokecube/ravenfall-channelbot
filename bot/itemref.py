"""The item reference the public site shows at `/items` and `/items/<slug>`.

The bot builds it from ravenpy's item definitions and the credit prices
(`data/item_values.json`) and saves it as `items.json` in the site's documents
folder (`site_items_path`) when it changes: `keep_item_reference` checks every
5 minutes (RavenNest's items load in the background after login), and
`?fetchitems` saves it at once. Like `help.json`
(`bot/helppage.py`): a file, so the page stays up while the bot is down. Stock
isn't in it: it changes too often for a file.

The file is packed to keep it small (about 500 KB before compression): the
category, type and material names are listed once (`C`, `T`, `M`) and each item
(`I`) refers to them by index. An item's keys, each left out when empty:

    n   name                      c   category index (`GROUPS`)
    u   its page's slug           t   type index (`ItemTypes` name)
    m   material index            mv  material number (the tier)
    lv  item level                p   credit price (0: can't be redeemed)
    sb  1 if soulbound            rq  [skill, level] to equip
    d   description               gs  gear stats, `MELEE_POWER:112;POISON_DAMAGE:25%`
    ef  [[effect, seconds (0: instant), share, at least]]
    cr  [craft skill or "", craft level, [[ingredient, amount]]]
    fl  [what a failed try gives, lowest and highest chance to succeed,
         1 if the chance doesn't rise with the level]
    mk  how many one try makes, when more than one
    ui  the items it's used in    dr  [gather skill, level, chance, cooldown seconds]
    rd  [raid tier, chance, season start month, season months, slayer level]
    im  its picture's id (`bot/itempictures.py`)
    en  enchantment slots         sp  vendor sell price   bp  vendor buy price
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bot.itempictures import load_picture_ids, picture_id, pictures_dir
from ravenpy import ravenpy
from ravenpy.ravenpy import Item
from utils.atomicfile import replace_text

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
ITEMS_FILE_NAME = "items.json"
# The page's category tabs, in order.
GROUPS = ("Raw Materials", "Materials", "Armor", "Weapons", "Accessories", "Gems", "Pets", "Pet Eggs", "Boats",
          "Food", "Potions", "Cosmetics", "Scrolls", "Keepsakes", "Oddities", "Other")
# The items RavenNest has as plain resources, told apart here as it does in its code: gems by name
# (RavenNest.Combat.Gems: the raw gem, and `<tier> <kind>` once enchanted, for a socket) and pet eggs
# and seeds by the description it writes for them (GameData.Gems).
_GEM_RE = re.compile(r"(?:(?:Chipped|Flawed|Polished|Flawless|Perfect) )?"
                     r"(?:Ruby|Sapphire|Emerald|Topaz|Amethyst|Onyx|Diamond|Shadowstone)")
_EGG_TEXT = "Hatches into a"
# What gathering, the sea and the pirates turn up for fun (RavenNest's OddFinds, Bottles and Mangrove).
_ODDITIES = frozenset((
    "Old Boot", "Quackers", "Pet Rock", "Birds Nest", "Lookalike Potato", "Very Good Stick",
    "Gavel of RavenMMO", "Tripping Pebble", "Message in a Bottle", "Golden Banana"))
_SLUG_RE = re.compile(r"[^a-z0-9]+")
# Beastmaster gear needs Taming at the item's level. RavenNest's items have no column for it:
# the rule is in its code (ItemLines.TamingLevelFor), by these materials.
_BEASTMASTER = (ravenpy.ItemMaterials.Fledgling.value, ravenpy.ItemMaterials.Wyrmkin.value)


def item_group(item: Item) -> str:
    """The item's category on the page (and in `!stock all --paste`'s list)."""
    cat = ravenpy.ItemCategory
    if item.category == cat.Resource:
        return _resource_group(item)
    match item.category:
        case cat.Armor:
            return "Armor"
        case cat.Weapon:
            return "Weapons"
        case cat.Ring | cat.Amulet:
            return "Accessories"
        case cat.Pet:
            return "Pets"
        case cat.Food:
            return "Food"
        case cat.Potion:
            return "Potions"
        case cat.Cosmetic | cat.Skin:
            return "Cosmetics"
        case cat.Scroll:
            return "Scrolls"
        case cat.Vehicle:
            return "Boats"
        case cat.QuestItem:  # the towers' quest chains give one each
            return "Keepsakes"
    return "Other"


def _resource_group(item: Item) -> str:
    if _GEM_RE.fullmatch(item.name):
        return "Gems"
    if _EGG_TEXT in (item.description or ""):
        return "Pet Eggs"
    if item.name in _ODDITIES:
        return "Oddities"
    if item.craft_ingredients:  # also ship parts, which no item's recipe uses
        return "Materials"
    if item.used_in or item.drop_skill is not None:
        return "Raw Materials"
    return "Other"  # leftovers of old versions, like the nuggets


def item_slug(name: str) -> str:
    """The item page's path part: `Abraxas 2H Axe` -> `abraxas-2h-axe`."""
    return _SLUG_RE.sub("-", name.lower()).strip("-") or "item"


def load_item_prices(path: str | os.PathLike[str]) -> dict[str, int]:
    """The credit prices by lowercase item name, or empty when the file can't be read."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("Couldn't read the credit prices %s", path, exc_info=True)
        return {}
    return {str(k).lower(): int(v) for k, v in data.items() if isinstance(v, (int, float))}


def _name(value: Any) -> str:
    return getattr(value, "name", "") or ""


def _num(value: float) -> int | float:
    """A whole number as an int, so the JSON is shorter."""
    return int(value) if float(value).is_integer() else round(float(value), 6)


def item_entry(item: Item, price: int, slug: str) -> dict[str, Any]:
    """One item's packed entry, with `c`, `t` and `m` still names (see `build_item_reference`)."""
    o: dict[str, Any] = {"n": item.name, "u": slug, "c": item_group(item)}
    if item.type is not None:
        o["t"] = item.type.name
    if item.material is not None:
        o["m"] = item.material.name
        o["mv"] = item.material.value
    o["lv"] = item.level
    o["p"] = 0 if item.soulbound else max(0, int(price))
    if item.soulbound:
        o["sb"] = 1
    if item.equip_requirements:
        req = max(item.equip_requirements, key=lambda r: r.level)
        o["rq"] = [req.skill.name, req.level]
    elif item.material is not None and _BEASTMASTER[0] <= item.material.value <= _BEASTMASTER[1]:
        o["rq"] = ["Taming", max(1, item.level)]
    if item.description:
        o["d"] = item.description
    if item.gear_stats:
        o["gs"] = item.gear_stats
    effects = [e for e in item.effects if _name(e.effect) and _name(e.effect) != "NoEffect"]
    if effects:
        o["ef"] = [[e.effect.name, _num(max(0, e.duration)), _num(e.percentage), _num(e.min_amount)]
                   for e in effects]
    if item.craft_ingredients or item.craft_skill is not None:
        o["cr"] = [_name(item.craft_skill), item.craft_level,
                   [[ing.item.name, ing.amount] for ing in item.craft_ingredients]]
    if item.craft_fail_item is not None and item.min_success_rate < 1:
        o["fl"] = [item.craft_fail_item.name, _num(item.min_success_rate), _num(item.max_success_rate),
                   int(item.is_fixed_success_rate)]
    if item.craft_amount > 1:
        o["mk"] = item.craft_amount
    if item.used_in:
        o["ui"] = sorted({u.name for u in item.used_in})
    if item.drop_skill is not None:
        o["dr"] = [item.drop_skill.name, item.drop_level, _num(item.drop_chance), _num(item.drop_cooldown)]
    if item.raid_drop_tier or item.raid_max_drop:
        o["rd"] = [item.raid_drop_tier, _num(item.raid_max_drop), item.raid_drop_month_start,
                   item.raid_drop_month_length, item.drop_slayer_requirement]
    if item.enchantments:
        o["en"] = item.enchantments
    if item.sell_price:
        o["sp"] = item.sell_price
    if item.buy_price:
        o["bp"] = item.buy_price
    return o


def build_item_reference(items: Iterable[Item], prices: Mapping[str, int],
                         pictures: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The packed file's content (without `updated_at`), items sorted by name.

    Args:
        items: Every item definition (`ravenpy.get_all_items()`).
        prices: Credit prices by lowercase name (`load_item_prices`).
        pictures: The saved pictures' ids (`load_picture_ids`).
    """
    entries = []
    used: set[str] = set()
    for item in sorted(items, key=lambda i: (i.name.lower(), i.id)):
        slug = base = item_slug(item.name)
        n = 2
        while slug in used:
            slug = f"{base}-{n}"
            n += 1
        used.add(slug)
        entry = item_entry(item, prices.get(item.name.lower(), 0), slug)
        if pid := picture_id(item, pictures or {}):
            entry["im"] = pid
        entries.append(entry)
    lists: dict[str, list[str]] = {"c": list(GROUPS), "t": [], "m": []}
    for o in entries:
        for key, names in lists.items():
            if key in o:
                if o[key] not in names:
                    names.append(o[key])
                o[key] = names.index(o[key])
    return {"v": SCHEMA_VERSION, "C": lists["c"], "T": lists["t"], "M": lists["m"], "I": entries}


def load_item_reference(path: str | os.PathLike[str]) -> dict[str, Any] | None:
    """The saved file, or None when there's none, it can't be read, or it's another version."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Couldn't read the item reference %s", path, exc_info=True)
        return None
    if not isinstance(data, dict) or data.get("v") != SCHEMA_VERSION or not isinstance(data.get("I"), list):
        return None
    return data


def save_item_reference(path: str | os.PathLike[str], content: dict[str, Any]) -> bool:
    """Saves the reference unless the saved one has the same content.

    Returns:
        Whether the file was written.
    """
    current = load_item_reference(path)
    if current is not None:
        current.pop("updated_at", None)
        if current == content:
            return False
    data = {**content, "updated_at": datetime.now(UTC).isoformat(timespec="seconds")}
    replace_text(path, json.dumps(data, ensure_ascii=False, separators=(",", ":")), prefix=".items.")
    return True


CHECK_INTERVAL_S = 300.0


def site_item_paths() -> tuple[str, str] | None:
    """(items.json path, credit prices path), or None when the site isn't set up (`SITE_PUBLIC_URL`)."""
    from bot.config import get_settings
    settings = get_settings()
    if not settings.site_public_url:
        return None
    return settings.site_items_path, settings.item_values_path


async def publish_site_items() -> bool:
    """Saves the site's item reference if it changed; False when the site is off or saving failed."""
    paths = site_item_paths()
    if paths is None:
        return False
    return await asyncio.to_thread(publish_item_reference, *paths)


async def keep_item_reference(interval: float = CHECK_INTERVAL_S) -> None:
    """Saves the reference now and whenever the items or prices change, checking every `interval` seconds."""
    if site_item_paths() is None:
        return
    while True:
        await publish_site_items()
        await asyncio.sleep(interval)


def publish_item_reference(path: str, prices_path: str) -> bool:
    """Builds the reference from the loaded items and saves it if it changed.

    Returns:
        Whether the site has a current reference (False if saving failed).
    """
    if not path:
        return False
    try:
        content = build_item_reference(ravenpy.get_all_items(), load_item_prices(prices_path),
                                       load_picture_ids(pictures_dir(path)))
        if save_item_reference(path, content):
            logger.info("Saved the item reference (%d items) to %s", len(content["I"]), path)
        return True
    except Exception:
        logger.exception("Couldn't save the item reference for the site")
        return False
