"""Kick's channel reward redemptions in the database: each one's state, and the steps between them.

A redemption goes from left to right, and each step happens once, however often it's asked for:

    NEW -> RUNNING -> ACCEPT -> ACCEPTED     the user got something, the points are spent
                   -> REJECT -> REJECTED     the points go back
                   -> QUEUED -> ACCEPT, REJECT    it paid for a scroll that's in the scroll queue
                   -> OPEN                   nobody knows; a person decides on Kick

ACCEPT and REJECT are decisions Kick hasn't confirmed yet. `move` is the only way to a new state, in
the caller's transaction. What a redemption gives can be written in that same transaction, and then
it's given if and only if the state changed.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.identity import current_user_id
from database.models import KickRedemption

NEW = "new"  # nothing has been done
RUNNING = "running"  # its handler runs, or ran when the bot stopped
QUEUED = "queued"
ACCEPT = "accept"
REJECT = "reject"
ACCEPTED = "accepted"
REJECTED = "rejected"
OPEN = "open"

SETTLED = (ACCEPTED, REJECTED)
KEPT = timedelta(days=90)


class AlreadyDecided(Exception):
    """A redemption isn't in the state it was expected in, so what was to be done with it must not be."""


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def add(session: AsyncSession, **values: Any) -> bool:
    """Save a redemption as NEW. False if it was there already."""
    result = await session.execute(
        insert(KickRedemption).values(note="", attempts=0, **values, state=NEW, updated_at=utcnow())
        .on_conflict_do_nothing()
    )
    if not result.rowcount:
        return False
    # The insert took the write lock, so no merge can come between
    user_id = await current_user_id(session, values["user_id"])
    if user_id != values["user_id"]:
        await session.execute(
            update(KickRedemption).where(KickRedemption.id == values["id"]).values(user_id=user_id)
            .execution_options(synchronize_session=False)
        )
    return True


async def move(session: AsyncSession, redemption_id: str, before: str | Iterable[str], state: str, note: str = "") -> bool:
    """Give a redemption a new state if it's in (one of) `before`. Whether it was."""
    result = await session.execute(
        update(KickRedemption)
        .where(KickRedemption.id == redemption_id,
               KickRedemption.state.in_([before] if isinstance(before, str) else list(before)))
        .values(state=state, updated_at=utcnow(), attempts=0, **({"note": note[:500]} if note else {}))
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)


async def refund(session: AsyncSession, redemption_id: str, before: str | Iterable[str], note: str = "") -> bool:
    """Like `move` to REJECT. One Kick accepted by itself can't be refunded, and ends ACCEPTED."""
    before = [before] if isinstance(before, str) else list(before)
    refundable = (await session.execute(
        select(KickRedemption.refundable).where(KickRedemption.id == redemption_id)
    )).scalar_one_or_none()
    if refundable is False:
        await move(session, redemption_id, before, ACCEPTED, f"Not refundable. {note}".strip())
        return False
    return await move(session, redemption_id, before, REJECT, note)


async def tried(session: AsyncSession, redemption_id: str) -> None:
    """Count a failed try to tell Kick what was decided."""
    await session.execute(
        update(KickRedemption).where(KickRedemption.id == redemption_id)
        .values(attempts=KickRedemption.attempts + 1).execution_options(synchronize_session=False)
    )


async def get(session: AsyncSession, redemption_id: str) -> KickRedemption | None:
    row = await session.get(KickRedemption, redemption_id, populate_existing=True)
    if row is not None:
        session.expunge(row)  # to be read after the session
    return row


async def known(session: AsyncSession, ids: Iterable[str]) -> set[str]:
    """Which of these redemptions are in the database."""
    ids, found = list(ids), set()
    for start in range(0, len(ids), 500):
        found |= set((await session.execute(
            select(KickRedemption.id).where(KickRedemption.id.in_(ids[start:start + 500]))
        )).scalars())
    return found


async def in_state(session: AsyncSession, channel_id: str, *states: str) -> list[KickRedemption]:
    """A town's redemptions in these states, the oldest first."""
    rows = list((await session.execute(
        select(KickRedemption).where(KickRedemption.channel_id == channel_id, KickRedemption.state.in_(states))
        .order_by(KickRedemption.redeemed_at, KickRedemption.id)
    )).scalars())
    session.expunge_all()  # to be read after the session
    return rows


async def purge(session: AsyncSession) -> None:
    """Forget the redemptions that were settled long ago."""
    await session.execute(
        delete(KickRedemption).where(KickRedemption.state.in_(SETTLED), KickRedemption.updated_at < utcnow() - KEPT)
        .execution_options(synchronize_session=False)
    )
