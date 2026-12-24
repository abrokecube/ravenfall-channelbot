"""Lists the chat commands that give a character's items to random characters in its town.

Every stack goes whole to one random character. The characters are the helper
characters in the giver's town (see scripts/giveall.py), one for each user, without the
giver. Each run picks again, unless it's given the same --seed.

Nothing is sent: the commands are printed and written to OUT_FILE, to paste into
the town's chat from the giver's account.

Run from the repo root:
    python -m scripts.giverandom abrokecube:1
    python -m scripts.giverandom abrokecube:1 --skip borkedcube --exclude Coal

What can't be given, and why an item in several stacks has odd amounts, is in
scripts/giveall.py, which reads the inventory.
"""
import argparse
import asyncio
import random

import aiohttp

from scripts.giveall import (
    add_giver_arguments,
    describe,
    find_giver,
    get_characters,
    log,
    read_gifts,
    write_commands,
)

OUT_FILE = "./output/give_random_commands.txt"


def find_recipients(chars: list[dict], giver: dict, skip: set[str]) -> list[str]:
    """The users with a character in the giver's town, without the giver and `skip`."""
    in_town = {c["user_name"].lower() for c in chars if c["channel_id"] == giver["channel_id"]}
    in_town.discard(giver["user_name"].lower())
    if unmatched := skip - in_town:
        log(f"--skip matched nobody in {giver['channel_name']} for: {', '.join(sorted(unmatched))}")
    return sorted(in_town - skip)


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="List the commands that give a character's items to random characters in its town."
    )
    add_giver_arguments(parser, OUT_FILE)
    parser.add_argument("--skip", action="append", default=[], metavar="USER", help="a user to give nothing (repeatable)")
    parser.add_argument("--seed", help="pick the same characters as another run with this seed")
    args = parser.parse_args()

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        chars = await get_characters(session, args)
        giver = find_giver(chars, *args.giver)
        recipients = find_recipients(chars, giver, {user.strip().lstrip("@").lower() for user in args.skip})
        if not recipients:
            raise SystemExit(f"There are no other helper characters in {giver['channel_name']}")
        gifts = await read_gifts(session, giver, args)

    rng = random.Random(args.seed)
    picks = [rng.choice(recipients) for _ in gifts]
    write_commands([f"{args.prefix}gift {user} {gift}" for user, gift in zip(picks, gifts)], args.out)
    log(f"{len(gifts)} commands, {describe(giver)} -> {len(set(picks))} of {len(recipients)} characters")
    log(f"Paste them in {giver['channel_name']}'s chat as {giver['user_name']}")


if __name__ == "__main__":
    asyncio.run(main())
