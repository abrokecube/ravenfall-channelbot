import json
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from database.models import (
    User, Channel, Character, SenderData, TwitchAuth, UserCredits, UserCreditTransaction, ControlLog,
    ControlSwitch, ControlBlockedCharacter, ControlBannedUser, AiHelpSwitch, AiHelpBannedUser, CommandBan,
    AiHelpTrustedUser, AiHelpMemory, AiHelpUserPreference, HelperAccount, HelperCharacter,
    HelperLeaver,
)
from database.identity import current_user_id, twitch_ids_by_name
from typing import Any, Iterable, Union, Optional, Tuple
from sqlalchemy import delete, func, or_, select, update
from datetime import UTC, datetime


async def get_user(
    session: AsyncSession,
    *, 
    id: Union[int, str] = None,
    name: str = None
):
    if isinstance(id, str):
        id = int(id)
    
    if id:
        result = await session.execute(
            select(User).where(User.twitch_id == id)
        )
    elif name:
        result = await session.execute(
            select(User).where(User.name == name)
        )
    else:
        return None
    
    user_obj = result.scalar_one_or_none()
    if user_obj is None:
        user_obj = User(
            twitch_id=id,
            name=name,
            display_name=name
        )
        session.add(user_obj)
        await session.flush()
    if name:
        user_obj.name = name
    return user_obj

async def get_channel(
    session: AsyncSession,
    *, 
    id: Union[int, str] = None,
    name: str = None
):
    if isinstance(id, str):
        id = int(id)

    if id:
        result = await session.execute(
            select(Channel).where(Channel.id == id)
        )
    elif name:
        result = await session.execute(
            select(Channel).where(Channel.name == name)
        )
    else:
        return None
    
    user_obj = result.scalar_one_or_none()
    if user_obj is None:
        user_obj = Channel(
            id=id,
            name=name
        )
        session.add(user_obj)
        await session.flush()
    if user_obj.name is None:
        user_obj.name = name
    return user_obj

async def get_character(
    session: AsyncSession,
    id: Union[int, str],
    *, 
    twitch_id: Union[int, str] = None,
    name: str = None,
):
    if isinstance(twitch_id, str):
        twitch_id = int(twitch_id)

    result = await session.execute(
        select(Character).where(Character.id == id)
    )
    
    user_obj = result.scalar_one_or_none()
    if user_obj is None:
        user_obj = Character(
            id=id,
            twitch_id=twitch_id
        )
        session.add(user_obj)
        await session.flush()
    await get_user(session, id=twitch_id, name=name)
    if name:
        user_obj.name = name  # update name if it was changed

    return user_obj

# Whose senders a lookup is about, by the platforms of the town's chat
TWITCH_SENDERS = ("twitch",)


def _senders_from(platform: str):
    """Rows of one platform's chatters. A Kick town may have both: `channel_platform_id` is the town's
    own key, which stays when it moves."""
    if platform == "kick":
        return SenderData.channel_platform == "kick"
    return or_(SenderData.channel_platform.is_(None), SenderData.channel_platform != "kick")


async def get_kick_sender_data(session: AsyncSession, channel_id: Union[int, str], user_name: str):
    """The Kick chatter known by `user_name` in a town, or None.

    Also None when several are: the official RavenBot sends the Ravenfall account's name for a
    linked chatter, which can be another chatter's Kick name.
    """
    rows = (await session.execute(
        select(SenderData).where(
            SenderData.channel_platform_id == str(channel_id), _senders_from("kick"),
            func.lower(SenderData.username) == user_name.lower(),
        )
    )).scalars().all()
    return rows[0] if len(rows) == 1 else None


async def get_kick_sender_by_id(session: AsyncSession, channel_id: Union[int, str], kick_id: str) -> dict[str, Any] | None:
    """The formatted sender data a town has of a Kick user, None without any."""
    row = (await session.execute(
        select(SenderData).where(
            SenderData.channel_platform_id == str(channel_id), _senders_from("kick"),
            SenderData.platform_id == str(kick_id),
        ).order_by(SenderData.id).limit(1)
    )).scalar_one_or_none()
    return None if row is None else _format_sender_data_row(row, safe=True)


async def record_kick_sender_data(session: AsyncSession, channel_id: Union[int, str], sender_json: dict) -> None:
    """Remember a Kick chatter's sender data for a town, by their Kick id (names change)."""
    kick_id = str(sender_json["PlatformId"])
    row = (await session.execute(
        select(SenderData).where(
            SenderData.channel_platform_id == str(channel_id), _senders_from("kick"),
            SenderData.platform_id == kick_id,
        ).order_by(SenderData.id).limit(1)
    )).scalar_one_or_none()
    if row is None:
        row = SenderData()
        session.add(row)
    _fill_sender_data(row, "kick", str(channel_id), sender_json)


async def get_sender_data(
    session: AsyncSession,
    channel_id: Union[int, str],
    user_name: str
):
    if isinstance(channel_id, int):
        channel_id = str(channel_id)
    result = await session.execute(
        select(SenderData)
        .where(
            SenderData.channel_platform_id == channel_id,
            _senders_from("twitch"),
            (SenderData.username == user_name) | (SenderData.display_name == user_name)
        )
    )
    sender_data = result.scalar_one_or_none()
    return sender_data

def _format_sender_data_row(sender_data: SenderData, *, safe: bool = False) -> dict[str, Any]:
    data = {
        "Id": sender_data.user_id,
        "CharacterId": sender_data.character_id,
        "Username": sender_data.username,
        "DisplayName": sender_data.display_name,
        "Color": sender_data.color,
        "Platform": sender_data.platform,
        "PlatformId": sender_data.platform_id,
        "IsBroadcaster": sender_data.is_broadcaster,
        "IsModerator": sender_data.is_moderator,
        "IsSubscriber": sender_data.is_subscriber,
        "IsVip": sender_data.is_vip,
        "IsGameAdministrator": sender_data.is_game_administrator,
        "IsGameModerator": sender_data.is_game_moderator,
        "SubTier": sender_data.sub_tier,
        "Identifier": sender_data.identifier,
    }
    if safe:
        data["IsBroadcaster"] = False
        data["IsModerator"] = False
        data["IsGameAdministrator"] = False
        data["IsGameModerator"] = False
    return data


async def get_formatted_sender_data(
    session: AsyncSession,
    channel_id: Union[int, str],
    user_name: str,
    platforms: Tuple[str, ...] = TWITCH_SENDERS,
):
    """The sender data of a town's chatter on one of `platforms`. Without ids when the bot
    hasn't seen them, or can't tell which of several they are."""
    sender_data = await get_sender_data(session, channel_id, user_name) if "twitch" in platforms else None
    if "kick" in platforms:
        on_kick = await get_kick_sender_data(session, channel_id, user_name)
        sender_data = None if sender_data is not None and on_kick is not None else sender_data or on_kick
    if sender_data is not None:
        return _format_sender_data_row(sender_data)
    else:
        return {
            "Id": "00000000-0000-0000-0000-000000000000",
            "CharacterId": "00000000-0000-0000-0000-000000000000",
            "Username": user_name,
            "DisplayName": user_name,
            "Color": "#7F7F7F",
            "Platform": "twitch",
            "PlatformId": None,
            "IsBroadcaster": False,
            "IsModerator": False,
            "IsSubscriber": False,
            "IsVip": False,
            "IsGameAdministrator": False,
            "IsGameModerator": False,
            "SubTier": 0,
            "Identifier": "1"
        }


async def get_channel_sender_map(
    session: AsyncSession,
    channel_id: Union[int, str],
    usernames: Optional[Iterable[str]] = None,
    *,
    safe: bool = True,
) -> dict[str, dict[str, Any]]:
    """Return lowercase username/display_name -> formatted Sender dict for `channel_id`'s Twitch chatters."""
    stmt = select(SenderData).where(SenderData.channel_platform_id == str(channel_id), _senders_from("twitch"))
    if usernames is not None:
        wanted = {name.lower() for name in usernames if name}
        if not wanted:
            return {}
        stmt = stmt.where(
            func.lower(SenderData.username).in_(wanted)
            | func.lower(SenderData.display_name).in_(wanted)
        )
    result = await session.execute(stmt)
    mapping: dict[str, dict[str, Any]] = {}
    for row in result.scalars():
        formatted = _format_sender_data_row(row, safe=safe)
        if row.username:
            mapping[row.username.lower()] = formatted
        if row.display_name:
            mapping.setdefault(row.display_name.lower(), formatted)
    return mapping

async def record_character_and_user(
    session: AsyncSession,
    # Character fields
    character_id: str,
    twitch_id: Union[int, str],
    # User fields
    user_name: Optional[str] = None,
    display_name: Optional[str] = None,
    name_tag_color: Optional[str] = None
) -> Tuple[User, Character]:
    """
    Create or update both a User and their associated Character in a single transaction.
    
    Args:
        session: The database session to use
        character_id: The unique ID of the character
        twitch_id: The Twitch ID of the user (primary key for User table)
        user_name: The display name of the user (optional)
        name_tag_color: The color for the user's name tag (optional)
        
    Returns:
        A tuple containing (user, character) objects
    """
    # Convert twitch_id to int if it's a string
    if isinstance(twitch_id, str):
        twitch_id = int(twitch_id)
    
    # Get or create user
    user = await get_user(session, id=twitch_id, name=user_name)
    
    # Update user fields if provided
    if user_name is not None:
        user.name = user_name
    if display_name is not None:
        user.display_name = display_name
    if name_tag_color is not None:
        user.name_tag_color = name_tag_color
    
    # Get or create character
    result = await session.execute(
        select(Character).where(Character.id == character_id)
    )
    character = result.scalar_one_or_none()
    
    if character is None:
        character = Character(
            id=character_id,
            twitch_id=twitch_id
        )
        session.add(character)
    
    # Link character to user
    character.user = user
    return user, character

async def record_user(
    session: AsyncSession,
    user_name: str,
    twitch_id: Union[int, str],
    name_tag_color: Optional[str] = None,
    display_name: Optional[str] = None,
) -> User:
    user = await get_user(session, name=user_name, id=twitch_id)
    if name_tag_color is not None:
        user.name_tag_color = name_tag_color
    if display_name is not None:
        user.display_name = display_name
    return user

async def record_sender_data(
    session: AsyncSession,
    channel_platform: str,
    channel_platform_id: Union[int, str],
    sender_json: dict,
) -> SenderData:
    if isinstance(channel_platform_id, int):
        channel_platform_id = str(channel_platform_id)  
    result = await get_sender_data(session, channel_platform_id, sender_json.get('Username')) 
    if result is None:
        sender_data = SenderData()
        session.add(sender_data)
    else:
        sender_data = result

    _fill_sender_data(sender_data, channel_platform, channel_platform_id, sender_json)
    return sender_data


def _fill_sender_data(sender_data: SenderData, channel_platform: str, channel_platform_id: str, sender_json: dict):
    sender_data.channel_platform = channel_platform
    sender_data.channel_platform_id = channel_platform_id
    sender_data.user_id = sender_json.get('Id')
    sender_data.character_id = sender_json.get('CharacterId')
    sender_data.username = sender_json.get('Username', '').lower()
    sender_data.display_name = sender_json.get('DisplayName')
    sender_data.color = sender_json.get('Color')
    sender_data.platform = sender_json.get('Platform')
    sender_data.platform_id = sender_json.get('PlatformId')
    sender_data.is_broadcaster = sender_json.get('IsBroadcaster')
    sender_data.is_moderator = sender_json.get('IsModerator')
    sender_data.is_subscriber = sender_json.get('IsSubscriber')
    sender_data.is_vip = sender_json.get('IsVip')
    sender_data.is_game_administrator = sender_json.get('IsGameAdministrator')
    sender_data.is_game_moderator = sender_json.get('IsGameModerator')
    sender_data.sub_tier = sender_json.get('SubTier')
    sender_data.identifier = sender_json.get('Identifier')

async def get_tokens_raw(session: AsyncSession, user_id: Union[int, str]) -> TwitchAuth | None:
    result = await session.execute(
        select(TwitchAuth).where(TwitchAuth.user_id == user_id)
    )
    return result.scalar_one_or_none()

async def get_tokens(session: AsyncSession, user_id: Union[int, str]) -> Tuple[str | None, str | None]:
    a = await get_tokens_raw(session, user_id)
    if a:
        return str(a.access_token), str(a.refresh_token)
    return None, None

async def update_tokens(session: AsyncSession, user_id: Union[int, str], access_token: str, refresh_token: str, user_name: str) -> None:
    result = await get_tokens_raw(session, user_id)
    if result is None:
        result = TwitchAuth(user_id=user_id, access_token=access_token, refresh_token=refresh_token, user_name=user_name)
        session.add(result)
    else:
        result.access_token = access_token
        result.refresh_token = refresh_token
        result.user_name = user_name

async def get_user_credits_raw(session: AsyncSession, user_id: Union[int, str]) -> UserCredits:
    result = await session.execute(
        select(UserCredits).where(UserCredits.user_id == user_id)
    )
    result_obj = result.scalar_one_or_none()
    if result_obj is None:
        user_credits = UserCredits(user_id=user_id, credits=0)
        session.add(user_credits)
        return user_credits
    return result_obj

async def get_user_credits(session: AsyncSession, user_id: Union[int, str]) -> int:
    """A user's balance. A Kick user's old id (bot/identity.py) gives that of the id it was merged into."""
    user_id = await current_user_id(session, user_id)
    credits = (await session.execute(
        select(UserCredits.credits).where(UserCredits.user_id == user_id)
    )).scalar_one_or_none()
    return credits or 0

async def add_credits(session: AsyncSession, user_id: Union[int, str], amount: int, description: str = "", record_transaction: bool=True) -> int:
    """Add to (or take from) a user's credits. Returns the transaction's id, -1 without one."""
    # Changes nothing, but takes the write lock. Until the commit, no merge can move the
    # credits elsewhere (`merge_user`), and no other session can add a second row for the user.
    await session.execute(
        update(UserCredits).where(UserCredits.user_id == user_id).values(credits=UserCredits.credits)
        .execution_options(synchronize_session=False)
    )
    user_id = await current_user_id(session, user_id)
    user_credits = await get_user_credits_raw(session, user_id)
    await session.flush()
    # Changed in the database, so an update from another session can't be overwritten
    await session.execute(
        update(UserCredits)
        .where(UserCredits.id == user_credits.id)
        .values(credits=UserCredits.credits + amount)
    )
    await session.refresh(user_credits)
    if record_transaction:
        transaction = UserCreditTransaction(user_id=user_id, credits=amount, description=description, timestamp=datetime.now())
        session.add(transaction)
        await session.flush()
        return transaction.id
    return -1

async def get_scroll_queue(session: AsyncSession, channel_id: Union[int, str]) -> list[int]:
    channel = await get_channel(session, id=channel_id)
    return channel.scroll_queue

async def update_scroll_queue(session: AsyncSession, channel_id: Union[int, str], queue: list[int]):
    channel = await get_channel(session, id=channel_id)
    channel.scroll_queue = queue


async def record_control_log(
    session: AsyncSession,
    *,
    channel_id: Union[int, str],
    channel_name: str,
    user_id: Union[int, str],
    user_login: str,
    character: str,
    raw_text: str,
    allowed: bool,
    identifier: Optional[str] = None,
    content: Any = None,
    sender_name: Optional[str] = None,
    refusal_reason: Optional[str] = None,
    timestamp: Optional[datetime] = None,
) -> ControlLog:
    """Persist one !control attempt (allowed or refused) to control_logs."""
    content_json = json.dumps(content) if identifier is not None else None
    entry = ControlLog(
        timestamp=timestamp or datetime.now(),
        channel_id=str(channel_id),
        channel_name=channel_name,
        user_id=str(user_id),
        user_login=user_login,
        character=character,
        raw_text=raw_text,
        allowed=allowed,
        identifier=identifier,
        content=content_json,
        sender_name=sender_name,
        refusal_reason=refusal_reason,
    )
    session.add(entry)
    await session.flush()
    return entry


async def get_recent_control_logs(
    session: AsyncSession,
    *,
    channel_id: Optional[Union[int, str]] = None,
    user_login: Optional[str] = None,
    character: Optional[str] = None,
    limit: int = 50,
) -> list[ControlLog]:
    """Return recent !control log rows, newest first."""
    stmt = select(ControlLog)
    if channel_id is not None:
        stmt = stmt.where(ControlLog.channel_id == str(channel_id))
    if user_login is not None:
        stmt = stmt.where(func.lower(ControlLog.user_login) == user_login.lower())
    if character is not None:
        stmt = stmt.where(func.lower(ControlLog.character) == character.lower())
    stmt = stmt.order_by(ControlLog.id.desc()).limit(limit)
    result = await session.execute(stmt)
    return list(result.scalars())


CONTROL_SWITCH_GLOBAL = "global"


async def load_control_switches(session: AsyncSession) -> dict[str, bool]:
    """Every saved !control switch, keyed by scope ("global" or a channel id)."""
    rows = (await session.execute(select(ControlSwitch))).scalars()
    return {row.scope: bool(row.enabled) for row in rows}


async def save_control_switch(session: AsyncSession, scope: Union[int, str], enabled: bool) -> None:
    """Save one !control switch."""
    await session.merge(ControlSwitch(scope=str(scope), enabled=enabled))
    await session.flush()


async def clear_town_control_switches(session: AsyncSession) -> None:
    """Remove every per-town !control switch, leaving the global one."""
    await session.execute(delete(ControlSwitch).where(ControlSwitch.scope != CONTROL_SWITCH_GLOBAL))
    await session.flush()


async def load_control_blocked_characters(session: AsyncSession) -> set[str]:
    """The lowercase names of every character !control may not drive."""
    rows = (await session.execute(select(ControlBlockedCharacter))).scalars()
    return {row.name for row in rows}


async def block_control_character(session: AsyncSession, name: str, added_by: Optional[str] = None) -> None:
    """Stop !control from driving `name`."""
    await session.merge(ControlBlockedCharacter(name=name.lower(), added_by=added_by, added_at=datetime.now()))
    await session.flush()


async def unblock_control_character(session: AsyncSession, name: str) -> bool:
    """Let !control drive `name` again. False if it wasn't blocked."""
    result = await session.execute(
        delete(ControlBlockedCharacter).where(ControlBlockedCharacter.name == name.lower())
    )
    await session.flush()
    return result.rowcount > 0


async def load_command_bans(session: AsyncSession) -> list[CommandBan]:
    """Every saved command ban, expired ones included."""
    return list((await session.execute(select(CommandBan))).scalars())


async def delete_command_bans(session: AsyncSession, ids: Iterable[int]) -> None:
    """Delete command bans by row id."""
    ids = list(ids)
    if ids:
        await session.execute(delete(CommandBan).where(CommandBan.id.in_(ids)))
        await session.flush()


async def move_old_command_bans(session: AsyncSession) -> int:
    """Move the bans in the old !control and !ask tables to `command_bans`. Returns how many there were."""
    saved = {(row.login, row.target) for row in await load_command_bans(session)}
    moved = 0
    for table, target in ((ControlBannedUser, "control"), (AiHelpBannedUser, "ask")):
        for row in list((await session.execute(select(table))).scalars()):
            if (row.login, target) not in saved:
                session.add(CommandBan(
                    login=row.login,
                    user_id=row.user_id,
                    target=target,
                    added_by=row.added_by,
                    # The old tables hold local times
                    added_at=row.added_at and row.added_at.astimezone(UTC).replace(tzinfo=None),
                ))
            await session.delete(row)
            moved += 1
    await session.flush()
    return moved


AI_HELP_SWITCH_GLOBAL = "global"


async def load_ai_help_switches(session: AsyncSession) -> dict[str, bool]:
    """Every saved !ask switch, keyed by scope ("global" or a channel id)."""
    rows = (await session.execute(select(AiHelpSwitch))).scalars()
    return {row.scope: bool(row.enabled) for row in rows}


async def save_ai_help_switch(session: AsyncSession, scope: Union[int, str], enabled: bool) -> None:
    """Save one !ask switch."""
    await session.merge(AiHelpSwitch(scope=str(scope), enabled=enabled))
    await session.flush()


async def clear_town_ai_help_switches(session: AsyncSession) -> None:
    """Remove every per-town !ask switch, leaving the global one."""
    await session.execute(delete(AiHelpSwitch).where(AiHelpSwitch.scope != AI_HELP_SWITCH_GLOBAL))
    await session.flush()


AI_HELP_MEMORY_GLOBAL = "global"


async def load_ai_help_trusted_users(session: AsyncSession) -> dict[str, Optional[str]]:
    """Every explicitly trusted !ask user, as {lowercase login: user id or None}."""
    rows = (await session.execute(select(AiHelpTrustedUser))).scalars()
    return {row.login: row.user_id for row in rows}


async def trust_ai_help_user(
    session: AsyncSession, login: str, user_id: Optional[str], added_by: Optional[str] = None
) -> None:
    """Add a Twitch user to the AI help trusted list."""
    __ = await session.merge(AiHelpTrustedUser(
        login=login.lower(),
        user_id=str(user_id) if user_id is not None else None,
        added_by=added_by,
        added_at=datetime.now(),
    ))
    await session.flush()


async def untrust_ai_help_user(session: AsyncSession, login: str) -> bool:
    """Remove a user from the AI help trusted list. False if they weren't trusted."""
    result = await session.execute(delete(AiHelpTrustedUser).where(AiHelpTrustedUser.login == login.lower()))
    await session.flush()
    return result.rowcount > 0


async def prune_expired_ai_help_memories(session: AsyncSession, now_utc: datetime) -> int:
    """Delete all AI help memories whose `expires_at` is at or before `now_utc`.

    Args:
        session: Active async SQLAlchemy session.
        now_utc: Current naive UTC timestamp.

    Returns:
        Number of deleted memory rows.
    """
    result = await session.execute(
        delete(AiHelpMemory).where(AiHelpMemory.expires_at.is_not(None), AiHelpMemory.expires_at <= now_utc)
    )
    await session.flush()
    return int(result.rowcount or 0)


async def list_ai_help_memories(
    session: AsyncSession, scopes: Iterable[str], now_utc: datetime, *, kind: Optional[str] = None
) -> list[AiHelpMemory]:
    """List non-expired AI help memories matching any scope in `scopes`.

    Args:
        session: Active async SQLAlchemy session.
        scopes: Scope identifiers (e.g. `[channel_id, "global"]`).
        now_utc: Current naive UTC timestamp.
        kind: Optional filter (`"always"` or `"recall"`).

    Returns:
        Matching `AiHelpMemory` rows ordered by kind then id.
    """
    scope_list = [str(s) for s in scopes if s]
    if not scope_list:
        return []
    stmt = (
        select(AiHelpMemory)
        .where(
            AiHelpMemory.scope.in_(scope_list),
            or_(AiHelpMemory.expires_at.is_(None), AiHelpMemory.expires_at > now_utc),
        )
        .order_by(AiHelpMemory.kind, AiHelpMemory.id)
    )
    if kind is not None:
        stmt = stmt.where(AiHelpMemory.kind == kind)
    return list((await session.execute(stmt)).scalars())


async def get_ai_help_memory(session: AsyncSession, memory_id: int) -> Optional[AiHelpMemory]:
    """Fetch a single AI help memory row by primary key."""
    return await session.get(AiHelpMemory, memory_id)


async def get_ai_help_memories_by_ids(
    session: AsyncSession, memory_ids: Iterable[int], scopes: Iterable[str], now_utc: datetime
) -> list[AiHelpMemory]:
    """Fetch non-expired memories matching `memory_ids` within `scopes`."""
    ids = [int(i) for i in memory_ids]
    scope_list = [str(s) for s in scopes if s]
    if not ids or not scope_list:
        return []
    stmt = (
        select(AiHelpMemory)
        .where(
            AiHelpMemory.id.in_(ids),
            AiHelpMemory.scope.in_(scope_list),
            or_(AiHelpMemory.expires_at.is_(None), AiHelpMemory.expires_at > now_utc),
        )
        .order_by(AiHelpMemory.id)
    )
    return list((await session.execute(stmt)).scalars())


async def count_ai_help_memories(
    session: AsyncSession, scope: str, kind: str, now_utc: datetime
) -> int:
    """Count non-expired memories for one `(scope, kind)` bucket."""
    stmt = (
        select(func.count(AiHelpMemory.id))
        .where(
            AiHelpMemory.scope == str(scope),
            AiHelpMemory.kind == kind,
            or_(AiHelpMemory.expires_at.is_(None), AiHelpMemory.expires_at > now_utc),
        )
    )
    return int((await session.execute(stmt)).scalar_one() or 0)


async def create_ai_help_memory(
    session: AsyncSession,
    *,
    scope: str,
    kind: str,
    topic: str,
    content: str,
    actor: str,
    now_utc: datetime,
    expires_at: Optional[datetime] = None,
) -> AiHelpMemory:
    """Insert a new AI help memory row and flush to populate its id."""
    row = AiHelpMemory(
        scope=str(scope),
        kind=kind,
        topic=topic,
        content=content,
        created_by=actor,
        updated_by=actor,
        created_at=now_utc,
        updated_at=now_utc,
        expires_at=expires_at,
    )
    session.add(row)
    await session.flush()
    return row


async def delete_ai_help_memory(session: AsyncSession, memory_id: int) -> bool:
    """Delete one AI help memory by id. Returns True if a row was deleted."""
    result = await session.execute(delete(AiHelpMemory).where(AiHelpMemory.id == int(memory_id)))
    await session.flush()
    return result.rowcount > 0


async def list_ai_help_user_prefs(session: AsyncSession, user_id: str) -> list[AiHelpUserPreference]:
    """List one user's saved `!ask` preferences, oldest first.

    Args:
        session: Active async SQLAlchemy session.
        user_id: The owner key (Twitch user id, or `login:<login>`).

    Returns:
        The user's rows ordered by id.
    """
    stmt = (
        select(AiHelpUserPreference)
        .where(AiHelpUserPreference.user_id == str(user_id))
        .order_by(AiHelpUserPreference.id)
    )
    return list((await session.execute(stmt)).scalars())


async def list_ai_help_user_prefs_by_login(session: AsyncSession, user_login: str) -> list[AiHelpUserPreference]:
    """List the saved `!ask` preferences last written under a lowercase login, oldest first.

    Args:
        session: Active async SQLAlchemy session.
        user_login: The login (any case).

    Returns:
        Matching rows ordered by id (several owners if a login changed hands).
    """
    stmt = (
        select(AiHelpUserPreference)
        .where(AiHelpUserPreference.user_login == str(user_login).lower())
        .order_by(AiHelpUserPreference.id)
    )
    return list((await session.execute(stmt)).scalars())


async def upsert_ai_help_user_pref(
    session: AsyncSession,
    *,
    user_id: str,
    user_login: Optional[str],
    key: str,
    key_norm: str,
    value: str,
    now_utc: datetime,
) -> AiHelpUserPreference:
    """Insert or overwrite one user's preference by its normalized key.

    Also refreshes `user_login` on all of the user's rows, so a renamed user is still
    found by their new login.

    Args:
        session: Active async SQLAlchemy session.
        user_id: The owner key.
        user_login: The owner's current lowercase login, or None to leave it.
        key: The display label.
        key_norm: The normalized key the upsert matches on.
        value: The preference value.
        now_utc: Current naive UTC timestamp.

    Returns:
        The saved row (flushed, with its id).
    """
    stmt = select(AiHelpUserPreference).where(
        AiHelpUserPreference.user_id == str(user_id),
        AiHelpUserPreference.key_norm == key_norm,
    )
    row = (await session.execute(stmt)).scalars().first()
    login = user_login.lower() if user_login else None
    if row is None:
        row = AiHelpUserPreference(
            user_id=str(user_id),
            user_login=login,
            key=key,
            key_norm=key_norm,
            value=value,
            created_at=now_utc,
            updated_at=now_utc,
        )
        session.add(row)
    else:
        row.key = key
        row.value = value
        row.updated_at = now_utc
    await session.flush()
    if login:
        __ = await session.execute(
            update(AiHelpUserPreference)
            .where(AiHelpUserPreference.user_id == str(user_id))
            .values(user_login=login)
            .execution_options(synchronize_session="fetch")
        )
        await session.flush()
    return row


async def delete_ai_help_user_pref_by_id(
    session: AsyncSession, user_id: str, pref_id: int
) -> Optional[AiHelpUserPreference]:
    """Delete one of a user's preferences by id (never another user's).

    Returns:
        The deleted row, or None if the user has no such preference.
    """
    stmt = select(AiHelpUserPreference).where(
        AiHelpUserPreference.id == int(pref_id),
        AiHelpUserPreference.user_id == str(user_id),
    )
    row = (await session.execute(stmt)).scalars().first()
    if row is None:
        return None
    await session.delete(row)
    await session.flush()
    return row


async def delete_ai_help_user_pref_by_key(
    session: AsyncSession, user_id: str, key_norm: str
) -> Optional[AiHelpUserPreference]:
    """Delete one of a user's preferences by normalized key.

    Returns:
        The deleted row, or None if the user has no such preference.
    """
    stmt = select(AiHelpUserPreference).where(
        AiHelpUserPreference.user_id == str(user_id),
        AiHelpUserPreference.key_norm == key_norm,
    )
    row = (await session.execute(stmt)).scalars().first()
    if row is None:
        return None
    await session.delete(row)
    await session.flush()
    return row


async def clear_ai_help_user_prefs(session: AsyncSession, user_id: str) -> int:
    """Delete all of one user's preferences.

    Returns:
        Number of deleted rows.
    """
    result = await session.execute(
        delete(AiHelpUserPreference).where(AiHelpUserPreference.user_id == str(user_id))
    )
    await session.flush()
    return int(result.rowcount or 0)


async def seen_user_id(session: AsyncSession, login: str) -> Optional[str]:
    """The Twitch id of a login the bot has seen play, or None. The login may be another user's by now."""
    found = await twitch_ids_by_name(session, login)
    return str(found[0]) if found else None


async def load_helper_accounts(session: AsyncSession) -> list[HelperAccount]:
    return list((await session.execute(select(HelperAccount).order_by(HelperAccount.login))).scalars())


async def load_helper_characters(session: AsyncSession) -> list[HelperCharacter]:
    return list((await session.execute(select(HelperCharacter))).scalars())


async def save_helper_characters(session: AsyncSession, rows: Iterable[HelperCharacter]) -> None:
    """Save characters, leaving out those whose account has been removed meanwhile."""
    rows = list(rows)
    if not rows:
        return
    accounts = set((await session.execute(
        select(HelperAccount.twitch_id).where(HelperAccount.twitch_id.in_({row.twitch_id for row in rows}))
    )).scalars())
    for row in rows:
        if row.twitch_id in accounts:
            await session.merge(row)
    await session.flush()


async def rename_helper_account(session: AsyncSession, twitch_id: str, login: str) -> None:
    await session.execute(update(HelperAccount).where(HelperAccount.twitch_id == twitch_id).values(login=login))
    await session.flush()


async def delete_helper_characters(session: AsyncSession, char_ids: Iterable[str]) -> None:
    await session.execute(delete(HelperCharacter).where(HelperCharacter.char_id.in_(list(char_ids))))
    await session.flush()


async def delete_helper_account(session: AsyncSession, twitch_id: str) -> None:
    """Delete a helper account and its characters."""
    await session.execute(delete(HelperCharacter).where(HelperCharacter.twitch_id == twitch_id))
    await session.execute(delete(HelperAccount).where(HelperAccount.twitch_id == twitch_id))
    await session.flush()


async def load_helper_leavers(session: AsyncSession) -> list[HelperLeaver]:
    """The helpers still to be put back in their towns, the longest gone first."""
    rows = list((await session.execute(select(HelperLeaver).order_by(HelperLeaver.left_at))).scalars())
    session.expunge_all()  # read after the session is over
    return rows


async def save_helper_leaver(session: AsyncSession, row: HelperLeaver) -> None:
    await session.merge(row)
    await session.flush()


async def delete_helper_leaver(session: AsyncSession, char_id: str) -> None:
    await session.execute(delete(HelperLeaver).where(HelperLeaver.char_id == char_id))
    await session.flush()
