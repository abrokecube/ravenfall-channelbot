"""Generate ravenpy/itemdefs.py (the Items enum) from ravenpy/data/items.json.

Run scripts.create_item_json first to refresh items.json.

    python -m scripts.create_item_defs           # asks before overwriting
    python -m scripts.create_item_defs --force   # overwrites without asking
"""

import argparse
import json
import re
from pathlib import Path

RAVENPY = Path(__file__).resolve().parent.parent / "ravenpy"
ITEMS_PATH = RAVENPY / "data" / "items.json"
DEFS_PATH = RAVENPY / "itemdefs.py"

HEADER = '''from enum import StrEnum


class Items(StrEnum):
    """Item definitions.

    These are the IDs for all items in the game.
    They are used for item lookups and comparisons.
    """

'''


def member_name(item_name: str) -> str:
    """'Abraxas 2H Axe' -> 'Abraxas2HAxe'."""
    return re.sub(r"[_\- ]+", " ", item_name).title().replace(" ", "")


def render(items: list[dict]) -> str:
    members: dict[str, str] = {}
    for item in items:
        name = member_name(item["name"])
        if name in members:
            print(f"warning: duplicate member {name} for {item['id']}, keeping {members[name]}")
            continue
        members[name] = item["id"]
    lines = [f'    {name} = "{item_id}"\n' for name, item_id in sorted(members.items())]
    return HEADER + "".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--force", action="store_true", help="overwrite itemdefs.py without asking")
    args = parser.parse_args()

    with open(ITEMS_PATH, encoding="utf-8") as f:
        items = json.load(f)
    text = render(items)

    if DEFS_PATH.exists() and not args.force:
        # Code elsewhere uses these member names: a renamed item breaks it
        answer = input(f"{DEFS_PATH} exists. Overwrite it? [y/N] ")
        if answer.strip().lower() != "y":
            raise SystemExit("Not written")
    with open(DEFS_PATH, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"Wrote {len(items)} items to {DEFS_PATH}")


if __name__ == "__main__":
    main()
