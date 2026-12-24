"""Lists the chat commands that give all of a character's items to another character.

Nothing is sent: the commands are printed and written to OUT_FILE, to paste into
the chat of the town the giver is in, from the giver's account.

Run from the repo root:
    python -m scripts.giveall abrokecube:1 borkedcube
    python -m scripts.giveall abrokecube:1 abrokecube:2
    python -m scripts.giveall abrokecube:1 borkedcube --equipped --exclude Coal

To another user the commands are `!gift <user>`, which reaches whichever of their
characters is in the same town. Between one user's own characters they are
`!send <index>`, which works across towns, but which RavenBot only takes from the
broadcaster of the town it's sent in.

What the game does with them (GiftItem.cs, SendItem.cs, ItemResolver.cs):
- One command moves at most one stack, so an item held in several stacks gets a
  command for each. The game caps the amount at the stack's size, so those
  commands ask for at least the largest stack, each one more than the last:
  Twitch drops a message that repeats the one before it.
- Soulbound items can't be given. If an item has a soulbound stack next to normal
  ones, the game may pick the soulbound one and refuse; these are warned about.
- Items with a skin on can't be given either, but the inventory read here doesn't
  say which have one, so their commands fail in chat.

Inventories come from ravenfall-multichat, so the giver must be one of its
characters. Its address is MULTICHAT_COMMAND_SERVER_HOST and _PORT, or the url in
config.toml, or --multichat. With --db they come from the bot's helper accounts in
that database and from RavenNest instead (scripts/helperdata.py), without multichat.
"""
import argparse
import asyncio
import os
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

import aiohttp
from dotenv import load_dotenv

from bot.config import load_channels
from ravenpy import ravenpy
from scripts.helperdata import log_in, read_inventories, saved_characters

load_dotenv()

ITEMS_URL = "https://www.ravenfall.stream/api/Items"
OUT_FILE = "./output/give_all_commands.txt"


def log(text: str = "") -> None:
    """Print to stderr, so stdout holds only the commands."""
    print(text, file=sys.stderr)


def parse_character(text: str) -> tuple[str, int | None]:
    """Split `user` or `user:index` (1-based) into its parts."""
    user, _, index = text.partition(":")
    user = user.strip().lstrip("@").lower()
    if not user or (index and not index.isdecimal()):
        raise argparse.ArgumentTypeError(f"{text!r} isn't <user> or <user>:<character index>")
    return user, int(index) if index else None


def default_multichat_url() -> str | None:
    host = os.getenv("MULTICHAT_COMMAND_SERVER_HOST")
    port = os.getenv("MULTICHAT_COMMAND_SERVER_PORT")
    if host and port:
        return f"http://{host.strip()}:{port.strip()}"
    try:
        config = tomllib.loads(Path("config.toml").read_text(encoding="utf-8"))
        return config["services"]["ravenfall_multichat"]["url"]
    except (OSError, KeyError):
        return None


async def get_json(session: aiohttp.ClientSession, url: str):
    async with session.get(url) as response:
        response.raise_for_status()
        return await response.json()


async def get_item_info(session: aiohttp.ClientSession) -> dict[str, tuple[str, bool]]:
    """Each item id's name and whether the item is always soulbound."""
    try:
        items = await get_json(session, ITEMS_URL)
        return {item["id"]: (item["name"], item["soulbound"]) for item in items}
    except (aiohttp.ClientError, TimeoutError) as e:
        log(f"Couldn't fetch the item list ({e!r}), using ravenpy's, which may miss new items")
        return {item.id: (item.name, item.soulbound) for item in ravenpy.get_all_items()}


def describe(char: dict) -> str:
    return f"{char['user_name']}:{char['index']} ({char['name']}, in {char['channel_name']})"


def list_gifts(
    items: list[dict],
    item_info: dict[str, tuple[str, bool]],
    *,
    include_equipped: bool = False,
    exclude: set[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """What to give, as `<item> <amount>` with one for each stack, and notes on what is left behind."""
    stacks: dict[str, list[int]] = defaultdict(list)
    soulbound_backpack: set[str] = set()
    soulbound_count = equipped_count = 0
    unknown: set[str] = set()
    excluded: set[str] = set()
    for item in items:
        if item["amount"] <= 0:
            continue
        if item["id"] not in item_info:
            unknown.add(item["id"])
            continue
        name, always_soulbound = item_info[item["id"]]
        if name.lower() in exclude:
            excluded.add(name.lower())
        elif item["soulbound"] or always_soulbound:
            soulbound_count += 1
            if not item["equipped"]:
                soulbound_backpack.add(name)
        elif item["equipped"] and not include_equipped:
            equipped_count += 1
        else:
            stacks[name].append(item["amount"])

    gifts = [
        f"{name} {max(amounts) + extra}"
        for name, amounts in sorted(stacks.items())
        for extra in range(len(amounts))
    ]

    notes = []
    if soulbound_count:
        notes.append(f"Left out {soulbound_count} soulbound stacks")
    if equipped_count:
        notes.append(f"Left out {equipped_count} equipped items (--equipped gives them too)")
    if unknown:
        notes.append(f"Left out {len(unknown)} items with unknown ids: {', '.join(sorted(unknown))}")
    if missing := exclude - excluded:
        notes.append(f"--exclude matched nothing for: {', '.join(sorted(missing))}")
    if blocked := sorted(soulbound_backpack & stacks.keys()):
        notes.append(f"May be refused, a soulbound one is in the inventory too: {', '.join(blocked)}")
    return gifts, notes


def add_giver_arguments(parser: argparse.ArgumentParser, out_file: str) -> None:
    """The arguments every script that gives a character's items takes."""
    parser.add_argument("giver", type=parse_character, help="<user>:<character index>, like abrokecube:1")
    parser.add_argument("--equipped", action="store_true", help="also give what the giver is wearing")
    parser.add_argument("--exclude", action="append", default=[], metavar="ITEM", help="an item to keep (repeatable)")
    parser.add_argument("--prefix", default="!", help="the town's game command prefix (default: !)")
    parser.add_argument("--multichat", default=default_multichat_url(), help="ravenfall-multichat's URL")
    parser.add_argument("--db", metavar="DATA.DB", help="use the bot's database and RavenNest instead of multichat")
    parser.add_argument("--out", default=out_file, help=f"where to write the commands (default: {out_file})")


async def get_characters(session: aiohttp.ClientSession, args: argparse.Namespace) -> list[dict]:
    """Every helper character: those multichat controls, or the bot's with `--db`."""
    if args.db:
        try:
            towns = {town.channel_id: town.channel_name for town in load_channels()}
        except OSError:
            towns = {}
        return saved_characters(args.db, towns)
    multichat = args.multichat
    if not multichat:
        raise SystemExit("No multichat address: set MULTICHAT_COMMAND_SERVER_HOST and _PORT, or pass --multichat or --db")
    try:
        return (await get_json(session, f"{multichat.rstrip('/')}/get_char_data"))["data"]
    except (aiohttp.ClientError, TimeoutError) as e:
        raise SystemExit(f"Couldn't reach multichat at {multichat}: {e!r}") from e


def find_giver(chars: list[dict], user: str, index: int | None) -> dict:
    user_chars = [c for c in chars if c["user_name"].lower() == user]
    if not user_chars:
        raise SystemExit(f"{user} isn't one of the helper characters")
    for char in user_chars:
        if char["index"] == index:
            return char
    listed = "\n".join(f"  {describe(char)}" for char in user_chars)
    raise SystemExit(f"Say which of {user}'s characters gives the items:\n{listed}")


async def read_gifts(session: aiohttp.ClientSession, giver: dict, args: argparse.Namespace) -> list[str]:
    """`list_gifts` for the giver's inventory, with its notes logged."""
    async def read_inventory() -> list[dict]:
        if args.db:
            return await read_inventories(await log_in(), [giver])
        return (await get_json(session, f"{args.multichat.rstrip('/')}/get_char_items/{giver['channel_id']}"))["data"]

    item_info, inventories = await asyncio.gather(get_item_info(session), read_inventory())
    for char in inventories:
        if char["user_name"] == giver["user_name"] and char["char_index"] == giver["index"]:
            break
    else:
        raise SystemExit(f"There is no inventory for {describe(giver)}")
    gifts, notes = list_gifts(
        char["items"],
        item_info,
        include_equipped=args.equipped,
        exclude={name.strip().lower() for name in args.exclude},
    )
    for note in notes:
        log(note)
    if not gifts:
        raise SystemExit("Nothing to give.")
    return gifts


def write_commands(commands: list[str], out: str) -> None:
    out_path = Path(out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(commands) + "\n", encoding="utf-8")
    print("\n".join(commands))
    log(f"\nWritten to {out_path.resolve()}")


def give_prefix(chars: list[dict], giver: dict, user: str, index: int | None, prefix: str) -> tuple[str, str]:
    """The command up to the item name, like `!gift borkedcube`, and who it reaches."""
    to_chars = [c for c in chars if c["user_name"].lower() == user]
    if user == giver["user_name"].lower():
        if index is None or index == giver["index"]:
            raise SystemExit(f"Say which of {user}'s other characters gets the items, like {user}:2")
        for char in to_chars:
            if char["index"] == index:
                return f"{prefix}send {index}", describe(char)
        raise SystemExit(f"{user} has no character {index}")

    in_town = next((c for c in to_chars if c["channel_id"] == giver["channel_id"]), None)
    if to_chars and (in_town is None or index not in (None, in_town["index"])):
        listed = "\n".join(f"  {describe(char)}" for char in to_chars)
        raise SystemExit(
            f"!gift only reaches a character in the giver's town, {giver['channel_name']}. {user} has:\n{listed}"
        )
    if in_town is None:
        log(f"{user} isn't one of the helper characters: check that they're in {giver['channel_name']}")
    return f"{prefix}gift {user}", describe(in_town) if in_town else user


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="List the commands that give all of a character's items to another character."
    )
    add_giver_arguments(parser, OUT_FILE)
    parser.add_argument("recipient", type=parse_character, help="<user>, or <user>:<character index>")
    args = parser.parse_args()

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        chars = await get_characters(session, args)
        giver = find_giver(chars, *args.giver)
        command, target = give_prefix(chars, giver, *args.recipient, args.prefix)
        gifts = await read_gifts(session, giver, args)

    write_commands([f"{command} {gift}" for gift in gifts], args.out)
    log(f"{len(gifts)} commands, {describe(giver)} -> {target}")
    log(f"Paste them in {giver['channel_name']}'s chat as {giver['user_name']}")
    if command.startswith(f"{args.prefix}send ") and giver["user_name"].lower() != giver["channel_name"].lower():
        log(f"RavenBot only takes !send from the broadcaster, and {giver['user_name']} isn't {giver['channel_name']}'s")


if __name__ == "__main__":
    asyncio.run(main())
