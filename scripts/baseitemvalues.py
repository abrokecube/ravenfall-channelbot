import os
import asyncio
import json
from pathlib import Path
from dotenv import load_dotenv
import ravenpy

load_dotenv()

PATH = Path(__file__).resolve().parent.parent / "data" / "base_item_values.json"


async def main():
    # Without the existing values every placeholder price of 1 would overwrite
    # a real one, so refuse to run instead of starting from nothing
    if not PATH.exists():
        raise SystemExit(f"{PATH} not found: refusing to rebuild it from scratch")
    with open(PATH, "r", encoding="utf-8") as f:
        existing: dict[str, int] = json.load(f)

    rf = ravenpy.RavenNest(os.getenv("RAVENFALL_API_USER"), os.getenv("RAVENFALL_API_PASS"))
    await rf.login()
    await rf.refresh_items()

    base_item_values: dict[str, int] = {}
    for item in ravenpy.get_all_items():
        if item.craft_ingredients:
            continue
        old = existing.get(item.name)
        if old == 0:
            # A value of 0 on file means not redeemable: never overwrite it
            base_item_values[item.name] = 0
            if item.sell_price != 0:
                print(f"{item.name}: kept 0, source price is {item.sell_price}")
        elif item.sell_price == 1 and old is not None:
            # A source price of 1 is a placeholder: keep the value already on file
            base_item_values[item.name] = old
            if old != 1:
                print(f"{item.name}: kept {old}, source price is 1")
        else:
            base_item_values[item.name] = item.sell_price
            if item.sell_price == 1:
                print(f"{item.name}: new item with placeholder price 1, set it by hand")

    with open(PATH, "w", encoding="utf-8") as f:
        json.dump(base_item_values, f, indent=4)


if __name__ == "__main__":
    asyncio.run(main())
