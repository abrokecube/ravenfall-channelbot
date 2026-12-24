"""Import ravenfall-multichat's helper accounts into the bot's database.

    python -m scripts.import_helpers <channels.json> <users.json> [--dry-run] [--db data.db]

Both files are multichat's: `channels.json` has the town of each account's characters, and
`users.json` the accounts' names. They're only read. Names and character ids come from RavenNest
(RAVENFALL_API_USER and RAVENFALL_API_PASS in .env), because the names in the file may be old.

Safe to run again: it adds what's missing and never moves a character that a game has shown the
bot since. An account RavenNest can't be asked about, or has no characters for, is reported and
left out. Restart the bot afterwards, since it only loads the accounts when it starts.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

import ravenpy
from bot.config import get_settings
from bot.helpers.refresh import ACCOUNTS_AT_ONCE, CHARACTERS_PER_ACCOUNT, AccountRead, logged_in, read_account
from bot.helpers.registry import NEVER_RANDOM_LOGINS, utcnow
from database.models import Base, HelperAccount, HelperCharacter
from database.utils import load_helper_accounts, load_helper_characters

TABLES = [HelperAccount.__table__, HelperCharacter.__table__]
READ_ATTEMPTS = 3


@dataclass
class Report:
    accounts_added: int = 0
    accounts_known: int = 0
    characters_added: int = 0
    characters_known: int = 0
    towns: Counter[str] = field(default_factory=Counter)  # town id -> characters the file puts there
    notes: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)  # accounts to run the import again for


def load_files(channels_path: str, users_path: str) -> tuple[dict[str, list[str | None]], dict[str, str]]:
    """Each account's town per character slot, and each account's name in users.json.

    Raises:
        ValueError: A file isn't what multichat writes.
    """
    channels = json.loads(Path(channels_path).read_text(encoding="utf-8"))
    users = json.loads(Path(users_path).read_text(encoding="utf-8"))
    if not isinstance(channels, dict) or not all(isinstance(v, list) for v in channels.values()):
        raise ValueError(f"{channels_path} isn't multichat's channels.json (the bot has a file of that name too)")
    if not isinstance(users, dict) or not all(isinstance(v, dict) and "name" in v for v in users.values()):
        raise ValueError(f"{users_path} isn't multichat's users.json")
    towns = {str(i): [str(t) if t is not None else None for t in slots] for i, slots in channels.items()}
    names = {str(i): user["name"].lower() for i, user in users.items()}
    return {i: towns.get(i, []) for i in {**towns, **names}}, names


async def read_accounts(rfapi: ravenpy.RavenNest, twitch_ids: list[str]) -> dict[str, AccountRead]:
    """Every account from RavenNest, trying again the ones that fail."""
    reads: dict[str, AccountRead] = {}
    waiting = list(twitch_ids)
    for _ in range(READ_ATTEMPTS):
        for start in range(0, len(waiting), ACCOUNTS_AT_ONCE):
            group = waiting[start:start + ACCOUNTS_AT_ONCE]
            reads |= zip(group, await asyncio.gather(*(read_account(rfapi, i) for i in group)))
        waiting = [i for i in waiting if reads[i].errors]
        if not waiting:
            break
    return reads


async def import_accounts(
    engine: AsyncEngine,
    towns: dict[str, list[str | None]],
    names: dict[str, str],
    reads: dict[str, AccountRead],
    *,
    dry_run: bool,
) -> Report:
    """Save the accounts that were read, unless it's a dry run, and report on all of them."""
    report = Report()
    async with engine.connect() as conn:
        exists = await conn.run_sync(lambda c: inspect(c).has_table(HelperAccount.__tablename__))
    if not exists and not dry_run:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=TABLES)
        exists = True

    async with AsyncSession(engine) as session:
        accounts = {a.twitch_id: a for a in await load_helper_accounts(session)} if exists else {}
        characters = {c.char_id: c for c in await load_helper_characters(session)} if exists else {}
        for twitch_id, slots in towns.items():
            _import_account(session, report, accounts, characters, twitch_id, slots, names.get(twitch_id),
                            reads[twitch_id])
        logins = {a.login for a in accounts.values()} | {r.characters[0].login for r in reads.values() if r.characters}
        if dry_run:
            await session.rollback()
        else:
            await session.commit()

    for login in sorted(NEVER_RANDOM_LOGINS - logins):
        report.notes.append(f"{login} should never be picked at random, but isn't one of the accounts")
    return report


def _import_account(
    session: AsyncSession,
    report: Report,
    accounts: dict[str, HelperAccount],
    characters: dict[str, HelperCharacter],
    twitch_id: str,
    slots: list[str | None],
    file_name: str | None,
    read: AccountRead,
) -> None:
    who = f"{file_name or 'unnamed account'} ({twitch_id})"
    if file_name is None:
        report.notes.append(f"{who} is only in channels.json")
    if read.errors:
        report.failed.append(f"{who}: {'; '.join(dict.fromkeys(read.errors))}")
        return
    if not read.characters:
        report.notes.append(f"{who} has no characters on RavenNest, left out")
        return
    login = read.characters[0].login
    if login != file_name:
        report.notes.append(f"{who} is called {login} on RavenNest")

    account = accounts.get(twitch_id)
    if account is None:
        report.accounts_added += 1
        never_random = bool({login, file_name} & NEVER_RANDOM_LOGINS)
        session.add(HelperAccount(
            twitch_id=twitch_id, login=login, never_random=never_random, added_by="import", added_at=utcnow(),
        ))
    else:
        report.accounts_known += 1
        account.login = login

    for char in read.characters:
        town = slots[char.index - 1] if char.index <= min(len(slots), CHARACTERS_PER_ACCOUNT) else None
        if town is None:
            report.notes.append(f"{char.label} has no town in channels.json")
        else:
            report.towns[town] += 1
        row = characters.get(char.char_id)
        if row is None:
            report.characters_added += 1
            session.add(HelperCharacter(
                char_id=char.char_id, twitch_id=twitch_id, char_index=char.index, town_id=town,
            ))
            continue
        report.characters_known += 1
        row.twitch_id, row.char_index = twitch_id, char.index
        if row.town_seen_at is None:
            row.town_id = town or row.town_id
        elif town is not None and town != row.town_id:
            report.notes.append(f"{char.label} stays in town {row.town_id}, where a game showed it, not {town}")

    read_slots = {c.index for c in read.characters}
    for number, town in enumerate(slots, start=1):
        if town is not None and number not in read_slots:
            why = (
                "RavenNest has no such character" if number <= CHARACTERS_PER_ACCOUNT
                else f"only characters 1 to {CHARACTERS_PER_ACCOUNT} are used"
            )
            report.notes.append(f"{login} #{number} is in town {town} in channels.json, but {why}")
    if len(slots) > CHARACTERS_PER_ACCOUNT:
        report.notes.append(f"{login} has {len(slots)} character slots in channels.json")


def print_report(report: Report, names: dict[str, str], *, dry_run: bool) -> None:
    print(f"Accounts: {report.accounts_added} new, {report.accounts_known} already there")
    print(f"Characters: {report.characters_added} new, {report.characters_known} already there")
    print("Towns in channels.json:")
    for town, count in report.towns.most_common():
        print(f"  {names.get(town, town)} ({town}): {count} characters")
    if report.notes:
        print("Worth a look:")
        for note in report.notes:
            print(f"  {note}")
    if report.failed:
        print("Not imported because RavenNest couldn't be read. Run this again:")
        for failure in report.failed:
            print(f"  {failure}")
    print("Dry run, nothing was saved" if dry_run else "Saved. Restart the bot to load the accounts")


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.import_helpers", description=__doc__.splitlines()[0])
    parser.add_argument("channels", help="multichat's channels.json")
    parser.add_argument("users", help="multichat's users.json")
    parser.add_argument("--dry-run", action="store_true", help="report what would change and save nothing")
    parser.add_argument("--db", default="data.db", help="the bot's database (default: data.db in this folder)")
    args = parser.parse_args(argv)

    # SQLite would make an empty database, and the bot would go on without the accounts
    if not Path(args.db).is_file():
        print(f"There's no database at {Path(args.db).resolve()}. Run this from the bot's folder or use --db")
        return 1
    try:
        towns, names = load_files(args.channels, args.users)
    except (OSError, ValueError) as e:
        print(e)
        return 1

    settings = get_settings()
    rfapi = ravenpy.RavenNest(settings.ravenfall_api_user, settings.ravenfall_api_pass)
    await rfapi.login()
    if not logged_in(rfapi):
        print("RavenNest refused the login, check RAVENFALL_API_USER and RAVENFALL_API_PASS in .env")
        return 1
    print(f"Reading {len(towns)} accounts from RavenNest...")
    reads = await read_accounts(rfapi, list(towns))

    engine = create_async_engine(f"sqlite+aiosqlite:///{args.db}", connect_args={"timeout": 30})
    try:
        report = await import_accounts(engine, towns, names, reads, dry_run=args.dry_run)
    finally:
        await engine.dispose()
    print_report(report, names, dry_run=args.dry_run)
    return 1 if report.failed else 0


if __name__ == "__main__":
    load_dotenv()
    sys.exit(asyncio.run(main()))
