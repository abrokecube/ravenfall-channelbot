"""Kick users in the database: their ids, and moving their data when an id changes.

bot/identity.py decides who somebody is; nothing else should write `kick_identities`.

An id in the other tables is a Twitch id when positive, and the negative of a Kick id for
a Kick user whose Ravenfall account has no Twitch login. `merge_user` moves everything from
such a negative id to a Twitch id. It runs in the caller's transaction, so all of it happens
or none, and running it again moves only what was written to the old id since.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import (
    AiHelpTrustedUser, AiHelpUserPreference, AutoJoinRefund, AutoJoinRefundClaim, Character, ChatMessage,
    CommandBan, ExchangeSession, IdentityChange, KickIdentity, KickRedemption, LootRecord, PendingExchangeDelivery, Reminder,
    User, UserCredits, UserCreditTransaction,
)

# Tables whose rows only need the new id, by the column holding it. `Column(String)` for all.
MOVED_COLUMNS = (
    ChatMessage.user_id,
    ExchangeSession.twitch_user_id,
    PendingExchangeDelivery.twitch_user_id,
    Reminder.user_id,
    LootRecord.user_id,
    AutoJoinRefund.twitch_id,
    # With the refunds, so that linking doesn't start a new 12-hour limit
    AutoJoinRefundClaim.twitch_id,
    AiHelpTrustedUser.user_id,
    KickRedemption.user_id,
)


_last_id = 0
_ban_id_lock = threading.Lock()


def new_ban_id() -> int:
    """An id for a `command_bans` row that no other ever had.

    SQLite gives a new row the id of the last deleted one, and the ban list in memory, changed
    after the database, could then take one for the other.
    """
    global _last_id
    with _ban_id_lock:
        _last_id = max(_last_id + 1, time.time_ns() // 1000)
        return _last_id


@dataclass
class BanChanges:
    """What happened to `command_bans`, for the list the bot keeps in memory."""

    removed: list[int] = field(default_factory=list)  # row ids
    saved: list[dict[str, Any]] = field(default_factory=list)  # rows added or changed

    def __bool__(self) -> bool:
        return bool(self.removed or self.saved)

    def save(self, row: CommandBan) -> None:
        self.saved.append({c.name: getattr(row, c.name) for c in CommandBan.__table__.columns})


async def current_user_id(session: AsyncSession, user_id: int | str) -> int | str:
    """The id a user's data is under now: `user_id`, or the Twitch id a Kick user's was merged into.

    To write under it, take the write lock first (any write does), so a merge can't come
    between.
    """
    try:
        number = int(user_id)
    except (TypeError, ValueError):
        return user_id
    if number >= 0:
        return user_id
    found = (await session.execute(
        select(KickIdentity.user_id).where(KickIdentity.kick_id == -number)
    )).scalar_one_or_none()
    return user_id if found is None or found == number else type(user_id)(found)


async def ensure_user(
    session: AsyncSession, user_id: int, *, name: str | None = None, display_name: str | None = None,
    color: str | None = None,
) -> None:
    """Make a user's row if there is none. An existing one of a Kick user gets the new names."""
    user = await session.get(User, user_id)
    if user is None:
        session.add(User(
            twitch_id=user_id, name=name, display_name=display_name or name,
            **({"name_tag_color": color} if color else {}),
        ))
        await session.flush()
        return
    if user_id > 0:
        return  # a Twitch user, whose names come from Twitch
    if name:
        user.name = name
    if display_name or name:
        user.display_name = display_name or name
    if color:
        user.name_tag_color = color


async def tie_character(session: AsyncSession, char_id: str, user_id: int) -> bool:
    """Make `user_id` the owner of a character. Whether that changed anything."""
    character = await session.get(Character, char_id)
    if character is None:
        session.add(Character(id=char_id, twitch_id=user_id))
    elif character.twitch_id != user_id:
        character.twitch_id = user_id
    else:
        return False
    await session.flush()
    return True


async def _move_credits(session: AsyncSession, old: int, new: int) -> int:
    rows = (await session.execute(select(UserCredits.credits).where(UserCredits.user_id == old))).scalars().all()
    if not rows:
        return 0
    amount = sum(credits or 0 for credits in rows)
    await session.execute(delete(UserCredits).where(UserCredits.user_id == old))
    if not amount:
        return 0
    target = (await session.execute(
        select(UserCredits.id).where(UserCredits.user_id == new).order_by(UserCredits.id).limit(1)
    )).scalar_one_or_none()
    if target is None:
        session.add(UserCredits(user_id=new, credits=amount))
    else:
        await session.execute(
            update(UserCredits).where(UserCredits.id == target)
            .values(credits=func.coalesce(UserCredits.credits, 0) + amount)
        )
    now = datetime.now()  # local, like every other transaction
    session.add_all([
        UserCreditTransaction(
            user_id=old, credits=-amount, timestamp=now, description=f"Moved to the linked Twitch account ({new})"),
        UserCreditTransaction(
            user_id=new, credits=amount, timestamp=now, description=f"Moved from the linked Kick account ({-old})"),
    ])
    return amount


async def _move_preferences(session: AsyncSession, old: str, new: str) -> None:
    """The newer of two preferences with the same key stays."""
    kept = {
        row.key_norm: row for row in (await session.execute(
            select(AiHelpUserPreference).where(AiHelpUserPreference.user_id == new)
        )).scalars()
    }
    for row in list((await session.execute(
        select(AiHelpUserPreference).where(AiHelpUserPreference.user_id == old).order_by(AiHelpUserPreference.id)
    )).scalars()):
        other = kept.get(row.key_norm)
        if other is not None:
            if other.updated_at >= row.updated_at:
                await session.delete(row)
                continue
            await session.delete(other)
            await session.flush()  # the key is unique per user
        row.user_id = new
        await session.flush()


def _lasts_longer(a: CommandBan, b: CommandBan) -> bool:
    return (a.expires_at or datetime.max) > (b.expires_at or datetime.max)


async def _bans_of(session: AsyncSession, user_id: str) -> list[CommandBan]:
    return list((await session.execute(
        select(CommandBan).where(CommandBan.user_id == user_id).order_by(CommandBan.id)
    )).scalars())


def _copy_ban(row: CommandBan, user_id: str) -> CommandBan:
    return CommandBan(
        id=new_ban_id(), login=row.login, platform=row.platform, user_id=user_id, target=row.target,
        reason=row.reason, added_by=row.added_by, added_at=row.added_at, expires_at=row.expires_at,
    )


async def _give_bans(session: AsyncSession, old: str, new: str, changes: BanChanges, *, move: bool) -> None:
    """Ban `new` from what `old` is banned from, taking the bans off `old` with `move`."""
    have: dict[str, CommandBan] = {}
    for row in await _bans_of(session, new):
        if row.target not in have or _lasts_longer(row, have[row.target]):
            have[row.target] = row
    for row in await _bans_of(session, old):
        same = have.get(row.target)
        if same is not None and not _lasts_longer(row, same):
            if move:
                changes.removed.append(row.id)
                await session.delete(row)
            continue
        if same is not None:
            changes.removed.append(same.id)
            await session.delete(same)
        if move:
            row.user_id = new
        else:
            row = _copy_ban(row, new)
            session.add(row)
        await session.flush()
        have[row.target] = row
        changes.save(row)


async def adopt_name_bans(
    session: AsyncSession, platform: str, login: str | None, user_id: int, changes: BanChanges,
) -> None:
    """Give a user the bans saved with only their login, when the ban couldn't find their id.

    A Kick login comes from Kick itself, so the ban becomes theirs. A Twitch login comes from
    RavenNest, which may have an old one, so the ban by name stays next to theirs.
    """
    if not login:
        return
    on_twitch = platform == "twitch"
    rows = list((await session.execute(
        select(CommandBan).where(
            CommandBan.user_id.is_(None), CommandBan.login == login.lower(),
            or_(CommandBan.platform.is_(None), CommandBan.platform == platform) if on_twitch
            else CommandBan.platform == platform,
        )
    )).scalars())
    have = {row.target for row in await _bans_of(session, str(user_id))} if on_twitch and rows else set()
    for row in rows:
        if on_twitch:
            if row.target in have:
                continue
            row = _copy_ban(row, str(user_id))
            session.add(row)
        else:
            row.user_id = str(user_id)
        await session.flush()
        changes.save(row)


async def merge_user(session: AsyncSession, old: int, new: int, changes: BanChanges) -> int:
    """Move everything of a Kick user (`old`, negative) to their Twitch id. Returns the credits moved.

    `user_credit_idle_earn` and `auto_raid_status` belong to characters, and come along with
    them. `control_logs` and the old rows of `user_credit_transaction` say what happened back
    then and stay. Queued scrolls (`channels.scroll_queue`) keep the old id, which
    `current_user_id` follows when one is refunded.
    """
    if old >= 0 or new <= 0:
        raise ValueError(f"Only a Kick user's own id merges into a Twitch id, not {old} into {new}")
    moved = await _move_credits(session, old, new)
    await session.execute(update(Character).where(Character.twitch_id == old).values(twitch_id=new))
    for column in MOVED_COLUMNS:
        await session.execute(
            update(column.class_).where(column == str(old)).values({column.key: str(new)})
            .execution_options(synchronize_session=False)
        )
    await _move_preferences(session, str(old), str(new))
    await _give_bans(session, str(old), str(new), changes, move=True)
    await session.execute(delete(User).where(User.twitch_id == old))
    return moved


async def copy_bans(session: AsyncSession, old: int, new: int, changes: BanChanges) -> None:
    """Ban a Kick user under their new id from what their old one is banned from, so unlinking is no way out."""
    await _give_bans(session, str(old), str(new), changes, move=False)


async def related_user_ids(session: AsyncSession, user_id: int | str, since: datetime) -> set[str]:
    """`user_id` and every id the same person had since `since` (naive UTC), by linking and unlinking."""
    found = {str(user_id)}
    try:
        number = int(user_id)
    except (TypeError, ValueError):
        return found
    known, new = {number}, {number}
    while new:
        rows = (await session.execute(
            select(IdentityChange.old_id, IdentityChange.new_id).where(
                IdentityChange.changed_at > since,
                or_(IdentityChange.old_id.in_(new), IdentityChange.new_id.in_(new)),
            )
        )).all()
        new = {i for row in rows for i in row} - known
        known |= new
    return found | {str(i) for i in known}


async def twitch_ids_by_name(session: AsyncSession, name: str) -> list[int]:
    """The Twitch ids of everyone the bot has seen play under this login. It may be another user's by now."""
    return list((await session.execute(
        select(User.twitch_id).where(func.lower(User.name) == name.lower(), User.twitch_id > 0)
        .order_by(User.twitch_id)
    )).scalars())
