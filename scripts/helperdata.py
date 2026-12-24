"""The helper accounts for scripts that run without the bot, once ravenfall-multichat is gone.

Who they are and their towns come from the bot's database (`data.db`, only read), and what
they have from RavenNest (RAVENFALL_API_USER and RAVENFALL_API_PASS in .env). The answers have
the shape of multichat's `get_char_data` and `get_char_items`, which the scripts were written for.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

import ravenpy

ACCOUNTS_AT_ONCE = 2


def saved_characters(db_path: str, town_names: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Every helper character the bot has saved, with its last known town."""
    if not Path(db_path).exists():
        raise SystemExit(f"Database not found: {db_path}")
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            rows = conn.execute(
                "SELECT c.char_id, c.twitch_id, a.login, c.char_index, c.town_id FROM helper_characters c "
                "JOIN helper_accounts a ON a.twitch_id = c.twitch_id ORDER BY a.login, c.char_index"
            ).fetchall()
    except sqlite3.OperationalError as e:
        raise SystemExit(f"Couldn't read the helper accounts in {db_path}: {e}") from e
    return [
        {
            "id": char_id, "twitch_id": twitch_id, "user_name": login, "index": index, "name": f"character {index}",
            "channel_id": town_id, "channel_name": (town_names or {}).get(town_id, town_id),
        }
        for char_id, twitch_id, login, index, town_id in rows
    ]


async def log_in() -> ravenpy.RavenNest:
    rf = ravenpy.RavenNest(os.getenv("RAVENFALL_API_USER"), os.getenv("RAVENFALL_API_PASS"))
    await rf.login()
    return rf


async def read_inventories(rf: ravenpy.RavenNest, characters: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The items of some of `saved_characters`. Stops the script if any can't be read: a part isn't the whole stock."""
    limit = asyncio.Semaphore(ACCOUNTS_AT_ONCE)

    async def read(saved: Mapping[str, Any]) -> dict[str, Any]:
        who = f"{saved['user_name']} #{saved['index']}"
        async with limit:
            try:
                char = await rf.get_character(saved["twitch_id"], str(saved["index"]))
            except Exception as e:
                raise LookupError(f"Couldn't read {who} from RavenNest: {e!r}") from e
        if char is None or char.char_id.lower() != saved["id"]:
            raise LookupError(f"RavenNest doesn't have {who} as the bot last saw it. Is the bot's database old?")
        return {
            "twitch_id": saved["twitch_id"], "user_name": saved["user_name"], "char_index": saved["index"],
            "items": [
                {"id": i.item.id, "amount": i.amount, "equipped": i.equipped, "soulbound": i.soulbound}
                for i in (*char.items, *char._equipment)
            ],
        }

    try:
        return await asyncio.gather(*(read(c) for c in characters))
    except LookupError as e:
        raise SystemExit(str(e)) from e
