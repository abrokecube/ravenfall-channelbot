from database import enums
from database.db import engine

from sqlalchemy import (
    Column, String, Integer, ForeignKey, Table, Enum, Boolean, DateTime, Float, JSON, Index
)
from sqlalchemy.orm import relationship, declarative_base
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import DeclarativeBase

import logging

logger = logging.getLogger(__name__)

class Base(AsyncAttrs, DeclarativeBase):
    pass


class User(Base):
    __tablename__ = 'users'

    # A Kick user without a linked Twitch login has the negative of their Kick id (bot/identity.py)
    twitch_id = Column(Integer, primary_key=True)
    name_tag_color = Column(String, default="#7F7F7F")
    name = Column(String)
    display_name = Column(String)
    
    characters = relationship("Character", back_populates='user')


class Channel(Base):
    __tablename__ = 'channels'

    id = Column(Integer, primary_key=True)
    name = Column(String)
    idle_earn_rate = Column(Integer, default=5)
    idle_earn_interval = Column(Integer, default=5*60)  # add credits every 5 minutes
    prefix = Column(JSON, nullable=False, default=["!"])
    scroll_queue = Column(JSON, nullable=False, default=[])


class Character(Base):
    __tablename__ = 'characters'
    
    id = Column(String, primary_key=True)

    twitch_id = Column(Integer, ForeignKey('users.twitch_id'))
    training = Column(String, default="None")
    user = relationship("User", back_populates='characters')

    auto_raid_status = relationship("AutoRaidStatus", back_populates='char', uselist=False)
    user_credit_idle_earn = relationship("UserCreditIdleEarn", back_populates='char', uselist=False)


class AutoRaidStatus(Base):
    __tablename__ = 'auto_raid_status'
    
    id = Column(Integer, primary_key=True)
    char_id = Column(String, ForeignKey('characters.id'), unique=True)
    auto_raid_count = Column(Integer, default=-1)
    char = relationship("Character", back_populates='auto_raid_status')

class SenderData(Base):
    __tablename__ = 'sender_data'
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    channel_platform = Column(String)
    channel_platform_id = Column(String)
    user_id = Column(String)  # uuid
    character_id = Column(String)  # uuid
    username = Column(String)
    display_name = Column(String)
    color = Column(String, nullable=True)
    platform = Column(String)
    platform_id = Column(String)
    is_broadcaster = Column(Boolean)
    is_moderator = Column(Boolean)
    is_subscriber = Column(Boolean)
    is_vip = Column(Boolean)
    is_game_administrator = Column(Boolean)
    is_game_moderator = Column(Boolean)
    sub_tier = Column(Integer)
    identifier = Column(String)

class TwitchAuth(Base):
    __tablename__ = 'twitch_auth'
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer)
    user_name = Column(String)
    access_token = Column(String)
    refresh_token = Column(String)

class KickAuth(Base):
    """A town channel's Kick login (bot/kick/). `kick_user_id` is a Kick id, never a Twitch one."""
    __tablename__ = 'kick_auth'

    kick_user_id = Column(Integer, primary_key=True, autoincrement=False)
    login = Column(String)
    access_token = Column(String, nullable=False)
    refresh_token = Column(String, nullable=False)
    scopes = Column(String, nullable=False, default="")  # space separated
    expires_at = Column(DateTime)  # naive UTC

class KickIdentity(Base):
    """A Kick user and the id the rest of the database knows them by (bot/identity.py).

    `user_id` is their Twitch id when their Ravenfall account is linked to a Twitch login,
    and the negative of `kick_id` otherwise. Only bot/identity.py changes it. Naive UTC.
    """
    __tablename__ = 'kick_identities'

    kick_id = Column(Integer, primary_key=True, autoincrement=False)
    user_id = Column(Integer, nullable=False, index=True)
    # Their Ravenfall account and one of its characters, once RavenNest showed the Kick login on it
    account_id = Column(String, nullable=True, index=True)
    char_id = Column(String, nullable=True)
    login = Column(String, nullable=True)  # lowercase, as Kick says it
    display_name = Column(String, nullable=True)
    color = Column(String, nullable=True)
    checked_at = Column(DateTime, nullable=True)  # when RavenNest last answered about them
    seen_at = Column(DateTime, nullable=True)


class KickRedemption(Base):
    """A channel reward somebody redeemed on Kick, and what came of it (bot/kick/rewards.py).

    `state` is one of database/kick_rewards.py's. Naive UTC. Kept 90 days after it's settled.
    """
    __tablename__ = 'kick_redemptions'

    id = Column(String, primary_key=True)  # Kick's id of the redemption
    channel_id = Column(String, nullable=False)  # the town's own key
    reward_id = Column(String, nullable=False)
    title = Column(String, nullable=False)
    cost = Column(Integer, nullable=False)
    user_id = Column(String, nullable=False)  # the bot's own id for them (bot/identity.py)
    login = Column(String, nullable=False)  # on Kick, lowercase
    display_name = Column(String, nullable=False)
    text = Column(String, nullable=False, default="")
    redeemed_at = Column(DateTime, nullable=False)
    refundable = Column(Boolean, nullable=False, default=True)  # False if Kick accepted it by itself
    state = Column(String, nullable=False, index=True)
    note = Column(String, nullable=False, default="")  # why, for a person reading this
    attempts = Column(Integer, nullable=False, default=0)  # at telling Kick
    updated_at = Column(DateTime, nullable=False)


class IdentityChange(Base):
    """A Kick user's id changing, because their Ravenfall account was linked or unlinked. Naive UTC."""
    __tablename__ = 'identity_changes'

    id = Column(Integer, primary_key=True, autoincrement=True)
    kick_id = Column(Integer, nullable=False, index=True)
    old_id = Column(Integer, nullable=False)
    new_id = Column(Integer, nullable=False)
    account_id = Column(String, nullable=True)
    changed_at = Column(DateTime, nullable=False)


class UserCredits(Base):
    __tablename__ = 'user_credits'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer)
    credits = Column(Integer, default=0)

class UserCreditIdleEarn(Base):
    __tablename__ = 'user_credit_idle_earn'
    
    id = Column(Integer, primary_key=True)
    char_id = Column(String, ForeignKey('characters.id'), unique=True)
    total_time = Column(Float, default=0)  # in seconds
    last_seen_timestamp = Column(DateTime)
    
    char = relationship('Character', back_populates='user_credit_idle_earn')

class UserCreditTransaction(Base):
    __tablename__ = 'user_credit_transaction'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer)
    credits = Column(Integer)
    description = Column(String)
    timestamp = Column(DateTime)
    
class ChatMessage(Base):
    """One Twitch chat line. Only the last 24 hours are kept by AI help."""
    __tablename__ = 'chat_messages'
    __table_args__ = (
        Index('ix_chat_messages_room_time', 'room_id', 'timestamp'),
        Index('ix_chat_messages_message_id', 'message_id', unique=True),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    room_name = Column(String, nullable=False)
    user_name = Column(String, nullable=False)
    content = Column(String, nullable=False)
    timestamp = Column(DateTime, nullable=False)
    reply_to_id = Column(Integer, ForeignKey('chat_messages.id'), nullable=True)
    user_id = Column(String, nullable=True)
    room_id = Column(String, nullable=True)
    message_id = Column(String, nullable=True)
    author_name = Column(String, nullable=True)
    author_kind = Column(String, nullable=True)
    reply_to_message_id = Column(String, nullable=True)

    reply_to = relationship("ChatMessage", remote_side=[id], backref="replies")


class ExchangeSession(Base):
    """One !exchange request, from the command to its last delivery. Purged after 60 days."""
    __tablename__ = 'exchange_sessions'

    id = Column(String, primary_key=True)  # EX-7F3A9C
    twitch_user_id = Column(String, nullable=False)
    user_login = Column(String, nullable=False)
    channel_id = Column(String, nullable=False)
    channel_name = Column(String)
    direction = Column(String, nullable=False)  # craft / uncraft
    item_id = Column(String)
    item_name = Column(String)
    count = Column(Integer)
    status = Column(String, nullable=False)
    # {item name: count}
    required = Column(JSON, default={})
    received = Column(JSON, default={})
    sent = Column(JSON, default={})
    returned = Column(JSON, default={})
    pending = Column(JSON, default={})
    baseline = Column(JSON, default={})
    suggested_account = Column(String)
    fee_trans_id = Column(Integer)
    refund_trans_id = Column(Integer)
    paused_seconds = Column(Float, default=0)
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime)
    ended_at = Column(DateTime)


class ExchangeLogEntry(Base):
    """A line from the bot.exchange logger that belongs to a session."""
    __tablename__ = 'exchange_log_entries'

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String, ForeignKey('exchange_sessions.id', ondelete='CASCADE'), index=True, nullable=False)
    timestamp = Column(DateTime, nullable=False)
    level = Column(String)
    message = Column(String)
    exc_text = Column(String)


class PendingExchangeDelivery(Base):
    """Items an exchange owes a user that could not be gifted yet, usually because they left."""
    __tablename__ = 'pending_exchange_deliveries'

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String, index=True)
    twitch_user_id = Column(String, nullable=False)
    user_login = Column(String, nullable=False)
    channel_id = Column(String, nullable=False)
    item_id = Column(String, nullable=False)
    item_name = Column(String)
    count = Column(Integer, nullable=False)
    kind = Column(String, nullable=False)  # output / refund
    reason = Column(String)
    # A gift whose result is unknown: checked against the user's count of the item when they return
    unconfirmed = Column(Boolean, default=False)
    baseline = Column(Integer)
    trans_id = Column(Integer)
    created_at = Column(DateTime, nullable=False)


class Reminder(Base):
    """A `remind` reminder, kept until it fires or its channel is gone.

    No foreign keys: the helper's `users`/`channels` tables have a different
    schema than this repo's, so the names are stored on the row instead.
    """
    __tablename__ = 'reminders'

    id = Column(Integer, primary_key=True, autoincrement=True)
    description = Column(String)
    start_time = Column(DateTime, nullable=False)
    end_time = Column(DateTime, nullable=False)
    user_id = Column(String, nullable=False)
    user_name = Column(String)
    channel_id = Column(String, nullable=False)
    channel_name = Column(String)
    platform = Column(String, nullable=True)  # whose chat it was set in, and `user_name` is from. None: Twitch


class ControlLog(Base):
    """One !control invocation, whether sent to the game or refused."""
    __tablename__ = 'control_logs'

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime, nullable=False, index=True)
    channel_id = Column(String, nullable=False, index=True)
    channel_name = Column(String, nullable=False)
    user_id = Column(String, nullable=False, index=True)
    user_login = Column(String, nullable=False)
    character = Column(String, nullable=False)
    raw_text = Column(String, nullable=False)
    allowed = Column(Boolean, nullable=False)
    identifier = Column(String, nullable=True)
    content = Column(String, nullable=True)
    sender_name = Column(String, nullable=True)
    refusal_reason = Column(String, nullable=True)


class ControlSwitch(Base):
    """The !control on/off switch, kept across restarts.

    `scope` is "global" or a town's channel id. No row means off.
    """
    __tablename__ = 'control_switches'

    scope = Column(String, primary_key=True)
    enabled = Column(Boolean, nullable=False)


class ControlBlockedCharacter(Base):
    """A streamer character that !control may not drive. Gifts to it still work."""
    __tablename__ = 'control_blocked_characters'

    name = Column(String, primary_key=True)  # lowercase login
    added_by = Column(String, nullable=True)
    added_at = Column(DateTime, nullable=True)


class CommandBan(Base):
    """A user banned from one of the bot's commands, in every town.

    Matched by user id when it was found at ban time, so a rename doesn't get
    around it, and by login otherwise. The id is the bot's own for a user (a negative
    one is a Kick user, see bot/identity.py). `target` is the command's own name in
    lowercase (its subcommands are banned too), or "*" for every command.
    Times are naive UTC; a ban without `expires_at` doesn't end.
    """
    __tablename__ = 'command_bans'

    id = Column(Integer, primary_key=True, autoincrement=True)
    login = Column(String, nullable=False)  # lowercase login at ban time
    platform = Column(String, nullable=True)  # whose login it is: kick, or None for Twitch
    user_id = Column(String, nullable=True)
    target = Column(String, nullable=False)
    reason = Column(String, nullable=True)
    added_by = Column(String, nullable=True)
    added_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)


class ControlBannedUser(Base):
    """The old !control bans. Only read at startup, to move them to `command_bans`."""
    __tablename__ = 'control_banned_users'

    login = Column(String, primary_key=True)  # lowercase login at ban time
    user_id = Column(String, nullable=True, index=True)
    added_by = Column(String, nullable=True)
    added_at = Column(DateTime, nullable=True)


class AiHelpSwitch(Base):
    """The !ask on/off switch, kept across restarts.

    `scope` is "global" or a town's channel id. With no rows !ask is on, because
    AI_HELP_ENABLED is already the opt-in.
    """
    __tablename__ = 'ai_help_switches'

    scope = Column(String, primary_key=True)
    enabled = Column(Boolean, nullable=False)


class AiHelpBannedUser(Base):
    """The old !ask bans. Only read at startup, to move them to `command_bans`."""
    __tablename__ = 'ai_help_banned_users'

    login = Column(String, primary_key=True)  # lowercase login at ban time
    user_id = Column(String, nullable=True, index=True)
    added_by = Column(String, nullable=True)
    added_at = Column(DateTime, nullable=True)


class AiHelpTrustedUser(Base):
    """A user trusted to add, edit, or delete AI help memories (in addition to moderators+)."""
    __tablename__ = 'ai_help_trusted_users'

    login = Column(String, primary_key=True)  # lowercase login, "kick:<login>" for a Kick one
    user_id = Column(String, nullable=True, index=True)
    added_by = Column(String, nullable=True)
    added_at = Column(DateTime, nullable=True)


class AiHelpMemory(Base):
    """Stream/community context remembered by AI help, separate from the knowledge base.

    `scope` is "global" or a channel id. `kind` is "always" (injected every turn) or
    "recall" (indexed and read on demand). `expires_at` (naive UTC) auto-deletes the row
    once passed.
    """
    __tablename__ = 'ai_help_memories'

    id = Column(Integer, primary_key=True, autoincrement=True)
    scope = Column(String, nullable=False, index=True)
    kind = Column(String, nullable=False, default='recall')
    topic = Column(String, nullable=False)
    content = Column(String, nullable=False)
    created_by = Column(String, nullable=True)
    updated_by = Column(String, nullable=True)
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    expires_at = Column(DateTime, nullable=True, index=True)


class AiHelpUserPreference(Base):
    """One chatter's saved personal preference for `!ask` (pronouns, timezone, main character, style).

    Kept apart from `AiHelpMemory`: these are untrusted, per-user rows that apply in
    every channel. `user_id` is the Twitch user id (or `login:<login>` without one),
    so a rename keeps them; `user_login` is the latest lowercase login, for mod lookups.
    `key_norm` is the lowercased, whitespace-collapsed `key` the upsert matches on.
    Times are naive UTC.
    """
    __tablename__ = 'ai_help_user_preferences'
    __table_args__ = (
        Index('ix_ai_help_user_prefs_user_key', 'user_id', 'key_norm', unique=True),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String, nullable=False, index=True)
    user_login = Column(String, nullable=True, index=True)
    key = Column(String, nullable=False)
    key_norm = Column(String, nullable=False)
    value = Column(String, nullable=False)
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)


class LootRecord(Base):
    """One player's loot from one event, as announced in chat (bot/lootlog.py). Kept 30 days.

    `player_name` is lowercase, `found_at` naive UTC. Rows from one drop burst share `event_id`.
    """
    __tablename__ = 'loot_records'
    __table_args__ = (
        Index('ix_loot_records_player_time', 'player_name', 'found_at'),
        Index('ix_loot_records_item_time', 'item_name', 'found_at'),
        Index('ix_loot_records_time', 'found_at'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    channel_id = Column(String, nullable=False)
    event_id = Column(String, nullable=False)
    source = Column(String, nullable=False)
    player_name = Column(String, nullable=False)
    user_id = Column(String, nullable=True)
    item_name = Column(String, nullable=False)
    amount = Column(Integer, nullable=False, default=1)
    found_at = Column(DateTime, nullable=False)



class AutoJoinRefund(Base):
    """The coins one raid or dungeon auto join cost a player, to claim back (bot/autojoinrefund.py).

    `twitch_id` is None until the character's Twitch ID is known (filled at claim).
    `claim_id` is the `autojoin_refund_claims` row that paid it, None while unclaimed.
    `timestamp` is naive UTC. Claimed rows are kept 30 days, unclaimed ones until claimed.
    """
    __tablename__ = 'autojoin_refunds'
    __table_args__ = (
        Index('ix_autojoin_refunds_user_claim', 'twitch_id', 'claim_id'),
        Index('ix_autojoin_refunds_char', 'char_id'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    twitch_id = Column(String, nullable=True)
    char_id = Column(String, nullable=False)
    channel_id = Column(String, nullable=False)
    kind = Column(String, nullable=False)  # raid or dungeon
    coins = Column(Integer, nullable=False)
    timestamp = Column(DateTime, nullable=False)
    claim_id = Column(Integer, nullable=True)


class AutoJoinRefundClaim(Base):
    """Coins paid out for auto join refunds, for the 12-hour per-player limit. Naive UTC. Kept 30 days."""
    __tablename__ = 'autojoin_refund_claims'
    __table_args__ = (
        Index('ix_autojoin_refund_claims_user_time', 'twitch_id', 'timestamp'),
        Index('ix_autojoin_refund_claims_channel_time', 'channel_id', 'timestamp'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    twitch_id = Column(String, nullable=False)
    channel_id = Column(String, nullable=False)
    coins = Column(Integer, nullable=False)
    timestamp = Column(DateTime, nullable=False)


class HelperAccount(Base):
    """One of the owner's helper accounts (bot/helpers/registry.py)."""
    __tablename__ = 'helper_accounts'

    twitch_id = Column(String, primary_key=True)
    login = Column(String, nullable=False)  # RavenNest's name for it, lowercase
    # Only used when asked for by name, never picked at random
    never_random = Column(Boolean, nullable=False, default=False)
    added_by = Column(String, nullable=True)
    added_at = Column(DateTime, nullable=True)  # naive UTC


class HelperCharacter(Base):
    """A helper account's character and the last town it was in.

    `town_seen_at` (naive UTC) is when a game first showed the character in `town_id`,
    None while the town is only what the import said.
    """
    __tablename__ = 'helper_characters'

    char_id = Column(String, primary_key=True)  # RavenNest's character id, lowercase
    twitch_id = Column(String, nullable=False, index=True)
    char_index = Column(Integer, nullable=False)  # 1-based
    town_id = Column(String, nullable=True)  # the town's channel id
    town_seen_at = Column(DateTime, nullable=True)


class HelperLeaver(Base):
    """A helper the bot took out of a town and still has to put back (bot/helpers/actions.py).

    Saved before the character leaves and deleted once the game shows it again. Naive UTC.
    """
    __tablename__ = 'helper_leavers'

    char_id = Column(String, primary_key=True)
    town_id = Column(String, nullable=False)  # the town's channel id
    reason = Column(String, nullable=False)  # relog or restart
    left_at = Column(DateTime, nullable=False)
    tries = Column(Integer, nullable=False, default=0)  # rejoins sent by restore_leavers
    next_try_at = Column(DateTime, nullable=False)  # when restore_leavers may try next


async def create_all_tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def update_schema():
    """
    Update the database schema by adding any missing columns to existing tables.
    This is a non-destructive operation that only adds missing columns.
    """
    from sqlalchemy import inspect, text
    
    async with engine.begin() as conn:
        # Create all tables if they don't exist
        await conn.run_sync(Base.metadata.create_all)
        
        # Get all tables in the metadata
        tables = Base.metadata.tables
        
        # Use a raw connection for inspection
        async with engine.connect() as inspection_conn:
            # Get the dialect-specific SQL for checking if a column exists
            dialect = engine.dialect.name
            
            for table_name, table in tables.items():
                # Get columns that should exist according to our models
                expected_columns = {column.name: column for column in table.columns}
                
                # Get existing columns from the database
                if dialect == 'sqlite':
                    # SQLite specific query
                    result = await inspection_conn.execute(
                        text(f"PRAGMA table_info({table_name})")
                    )
                    existing_columns = {row[1]: row for row in result.fetchall()}
                elif dialect == 'postgresql':
                    # PostgreSQL specific query
                    result = await inspection_conn.execute(
                        text("""
                            SELECT column_name 
                            FROM information_schema.columns 
                            WHERE table_name = :table_name
                        """),
                        {'table_name': table_name}
                    )
                    existing_columns = {row[0]: row for row in result.fetchall()}
                else:
                    # Fallback for other databases
                    inspector = inspect(engine)
                    existing_columns = {
                        col['name']: col 
                        for col in await conn.run_sync(
                            lambda conn: inspector.get_columns(table_name, connection=conn)
                        )
                    }
                
                # Find columns that are in our models but not in the database
                columns_to_add = [
                    column for column_name, column in expected_columns.items()
                    if column_name not in existing_columns
                ]
                
                # Add missing columns
                for column in columns_to_add:
                    column_type = column.type.compile(engine.dialect)
                    column_name = column.name  # Get the raw column name without table prefix
                    
                    # Handle column defaults
                    default = ""
                    if column.default is not None:
                        if column.default.is_scalar:
                            # Properly quote string literals in SQL
                            default_value = column.default.arg
                            
                            is_json = False
                            if isinstance(column.type, JSON):
                                is_json = True
                            
                            if is_json:
                                import json
                                default_value = f"'{json.dumps(default_value)}'"
                            elif isinstance(default_value, str):
                                default_value = f"'{default_value}'"
                            
                            default = f"DEFAULT {default_value}"
                        elif column.default.is_callable:
                            default = f"DEFAULT {column.default.arg()}"
                    
                    # Handle NULL/NOT NULL
                    nullable = "NULL" if column.nullable else "NOT NULL"
                    
                    # Build and execute the ALTER TABLE statement
                    alter_stmt = f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type} {default} {nullable}"
                    
                    try:
                        await conn.execute(text(alter_stmt))
                        logger.info(f"Added column {column_name} to table {table_name}")
                    except Exception as e:
                        logger.error(f"Error adding column {column_name} to table {table_name}: {e}")
                        logger.error(f"SQL: {alter_stmt}")

        # Indexes on tables that already existed before the model gained them.
        for statement in (
            "CREATE INDEX IF NOT EXISTS ix_chat_messages_room_time ON chat_messages (room_id, timestamp)",
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_chat_messages_message_id ON chat_messages (message_id)",
        ):
            try:
                await conn.execute(text(statement))
            except Exception as e:
                logger.error(f"Could not create chat message index: {e}")
