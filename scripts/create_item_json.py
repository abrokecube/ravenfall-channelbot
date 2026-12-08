"""Download the item data from RavenNest into ravenpy/data/items.json.

ravenpy loads that file at import so items are known before login. Run
scripts.create_item_defs afterwards to bring the Items enum up to date.

    python -m scripts.create_item_json
"""

import asyncio
import json
import os
from pathlib import Path

from dotenv import load_dotenv

import ravenpy

PATH = Path(__file__).resolve().parent.parent / "ravenpy" / "data" / "items.json"


async def main():
    load_dotenv()
    rf = ravenpy.RavenNest(os.getenv("RAVENFALL_API_USER"), os.getenv("RAVENFALL_API_PASS"))
    if not await rf._authenticate():
        raise SystemExit("RavenNest login failed: check RAVENFALL_API_USER and RAVENFALL_API_PASS")
    await rf.refresh_items()
    items = ravenpy.get_raw_item_data()
    with open(PATH, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)
    print(f"Wrote {len(items)} items to {PATH}")


if __name__ == "__main__":
    asyncio.run(main())
