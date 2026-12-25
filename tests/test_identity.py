"""Who Kick users are (bot/identity.py) and moving their data when they turn out to be linked (database/identity.py)."""

import asyncio
import os
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from bot import autojoinrefund, identity
from bot.commands.bans import ALL_COMMANDS, CommandBans, find_user
from bot.commands.exceptions import CommandError
from bot.commands.global_context import GlobalContext
from bot.config import KICK, TWITCH
from bot.creditlocks import CreditLocks, credit_locks
from bot.identity import (
    Account, Identities, KickId, UserChange, is_bot, is_bot_user, is_kick_only, is_owner, is_owner_user,
    kick_id_of, platform_of, subscribe, utcnow,
)
from database import identity as db_identity, utils as db_utils
from database.models import (
    AiHelpTrustedUser, AiHelpUserPreference, AutoJoinRefund, AutoJoinRefundClaim, Base, Character, ChatMessage,
    CommandBan, ExchangeSession, IdentityChange, KickIdentity, KickRedemption, LootRecord, PendingExchangeDelivery,
    Reminder, User, UserCreditIdleEarn, UserCredits, UserCreditTransaction,
)
from tests.async_case import AsyncTestCase
from tests.test_channel_bugfixes import set_env

KICK_USER = KickId(55)
TWITCH_ID = 777
ACCOUNT = "aaaaaaaa-0000-0000-0000-000000000001"
OTHER_ACCOUNT = "aaaaaaaa-0000-0000-0000-000000000002"
CHAR = "cccccccc-0000-0000-0000-000000000001"
OTHER_CHAR = "cccccccc-0000-0000-0000-000000000002"


def player(account=ACCOUNT, char=CHAR, *, twitch=None, kick=None, names=("Person", "Kicker")):
    """RavenNest's JSON for a character of an account with these logins."""
    connections = []
    if twitch:
        connections.append({"platform": "twitch", "platformId": str(twitch), "platformUserName": names[0]})
    if kick:
        connections.append({"platform": "kick", "platformId": str(kick), "platformUserName": names[1]})
    return {"id": char, "userId": account, "connections": connections}


class FakeNest:
    """RavenNest's two lookups. `accounts` maps an account id to its player JSON."""

    def __init__(self):
        self._auth = True
        self.players: list[dict] = []
        self.asked: list[str] = []
        self.down = False
        self.gate: asyncio.Event | None = None

    async def _get(self, path):
        self.asked.append(path)
        if self.gate is not None:
            await self.gate.wait()
        if self.down:
            raise ConnectionError("RavenNest is down")
        for data in self.players:
            if path in (f"/Players/{data['id']}", f"/Players/v2/{data['userId']}/1"):
                return data
        return {}


class DBCase(AsyncTestCase):
    """A database in a temporary file, so that sessions really are separate connections."""

    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.dir.cleanup)
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{os.path.join(self.dir.name, 'test.db')}", connect_args={"timeout": 30},
        )

        @event.listens_for(self.engine.sync_engine, "connect")
        def no_fsync(connection, _record):
            connection.execute("PRAGMA synchronous=OFF")  # only a power cut needs it, and it's slow

        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(self.engine) as session:
                try:
                    yield session
                    await session.commit()
                except BaseException:
                    await session.rollback()
                    raise

        self.session = session_factory
        self.now = 1000.0
        self.nest = FakeNest()
        self.identities = Identities(self.nest, session_factory, clock=lambda: self.now)
        self.changes: list[UserChange] = []
        subscribe(self._changed)
        self.addCleanup(credit_locks._aliases.clear)
        await self.identities.load()

    async def asyncTearDown(self):
        await self.identities.stop()
        await self.engine.dispose()

    def _changed(self, change):
        self.changes.append(change)

    async def add(self, *rows):
        async with self.session() as session:
            session.add_all(rows)

    async def rows(self, model, *where):
        async with self.session() as session:
            found = list((await session.execute(select(model).where(*where))).scalars())
            session.expunge_all()
        return found

    async def credits(self, user_id):
        async with self.session() as session:
            return await db_utils.get_user_credits(session, user_id)

    async def raw_credits(self, user_id):
        return sum(r.credits for r in await self.rows(UserCredits, UserCredits.user_id == user_id))

    async def give(self, user_id, amount):
        async with self.session() as session:
            await db_utils.add_credits(session, user_id, amount, "test")

    async def see(self, kick=KICK_USER, account_id=None, **names):
        return await self.identities.resolve(kick, account_id=account_id, **names)

    async def link(self, kick=KICK_USER, twitch=TWITCH_ID, account=ACCOUNT, char=CHAR):
        """RavenNest now lists both logins on the account, and its character is looked up."""
        self.nest.players = [p for p in self.nest.players if p["userId"] != account]
        self.nest.players.append(player(account, char, twitch=twitch, kick=kick.value if kick else None))
        await self.identities.look_up_character(char)


class IdTests(unittest.TestCase):
    def test_a_kick_id_is_no_number(self):
        for bad in (-5, 0, "-5", "", None, "server-request", "٣", True, 5.5):
            self.assertIsNone(KickId.try_parse(bad), bad)
        self.assertEqual(KickId.parse(" 55 "), KICK_USER)
        self.assertNotEqual(KICK_USER, 55)
        with self.assertRaises(TypeError):
            int(KICK_USER)
        self.assertEqual(KICK_USER.own_user_id, -55)

    def test_what_an_id_says(self):
        self.assertTrue(is_kick_only("-55"))
        self.assertTrue(is_kick_only(-55))
        for other in (55, "55", None, "", "abc"):
            self.assertFalse(is_kick_only(other), other)
        self.assertEqual(kick_id_of("-55"), KICK_USER)
        self.assertIsNone(kick_id_of(55))
        self.assertEqual((platform_of(-1), platform_of(1)), (KICK, TWITCH))

    def test_the_owner_and_the_bot_on_each_platform(self):
        set_env(self, OWNER_TWITCH_ID="1", OWNER_KICK_ID="2", BOT_USER_ID="3", KICK_BOT_USER_ID="4")
        self.assertTrue(is_owner(TWITCH, "1") and is_owner(KICK, 2) and is_bot(TWITCH, "3") and is_bot("Kick", "4"))
        # The same number on the other platform is somebody else
        self.assertFalse(is_owner(KICK, "1") or is_owner(TWITCH, "2") or is_bot(KICK, "3") or is_bot(TWITCH, "4"))
        self.assertFalse(is_owner(None, "1") or is_owner(TWITCH, None))
        self.assertTrue(is_owner_user(1) and is_owner_user("-2") and is_bot_user("3") and is_bot_user(-4))
        self.assertFalse(is_owner_user("2") or is_owner_user("-1") or is_bot_user("4") or is_owner_user(None))

    def test_unset_ids_match_nobody(self):
        set_env(self, OWNER_TWITCH_ID="", OWNER_KICK_ID="", BOT_USER_ID="", KICK_BOT_USER_ID="")
        for value in ("", None, "None", "0"):
            self.assertFalse(is_owner(KICK, value) or is_owner(TWITCH, value) or is_owner_user(value))


class ResolveTests(DBCase):
    async def test_an_unknown_kick_user_gets_the_negative_of_their_id(self):
        found = await self.see(login="Someone", display_name="SomeOne")
        self.assertEqual((found.user_id, found.linked, found.login), (-55, False, "someone"))
        user, = await self.rows(User)
        self.assertEqual((user.twitch_id, user.name, user.display_name), (-55, "someone", "SomeOne"))
        self.assertEqual(self.nest.asked, [], "there is nothing to ask RavenNest about")

    async def test_a_kick_id_equal_to_a_twitch_id_is_another_person(self):
        await self.give(55, 1000)
        found = await self.see(login="someone")
        self.assertEqual(await self.credits(found.user_id), 0)
        await self.give(found.user_id, 5)
        self.assertEqual((await self.credits(55), await self.credits(-55)), (1000, 5))

    async def test_a_raw_id_is_refused(self):
        with self.assertRaises(TypeError):
            await self.identities.resolve(55)

    async def test_the_same_name_on_twitch_links_nobody(self):
        await self.add(User(twitch_id=TWITCH_ID, name="someone"))
        self.assertEqual((await self.see(login="someone")).user_id, -55)

    async def test_the_account_a_message_names_must_list_the_kick_login(self):
        self.nest.players = [player(twitch=TWITCH_ID, kick=99)]
        found = await self.see(account_id=ACCOUNT)
        self.assertEqual(found.user_id, -55)
        self.assertEqual(self.identities.known(KickId(99)).user_id, TWITCH_ID, "the one RavenNest did name")
        await self.see(account_id=ACCOUNT)
        self.assertEqual(len(self.nest.asked), 1, "a wrong account isn't asked about again right away")

    async def test_a_linked_user_gets_their_twitch_id(self):
        self.nest.players = [player(twitch=TWITCH_ID, kick=55)]
        found = await self.see(account_id=ACCOUNT.upper(), login="someone")
        self.assertEqual((found.user_id, found.account_id, found.char_id), (TWITCH_ID, ACCOUNT, CHAR))
        char, = await self.rows(Character)
        self.assertEqual((char.id, char.twitch_id), (CHAR, TWITCH_ID))

    async def test_a_kick_only_account_has_its_character_under_the_negative_id(self):
        self.nest.players = [player(kick=55)]
        self.assertEqual((await self.see(account_id=ACCOUNT)).user_id, -55)
        self.assertEqual((await self.rows(Character))[0].twitch_id, -55)

    async def test_ravennest_down(self):
        self.nest.down = True
        self.assertEqual((await self.see(account_id=ACCOUNT)).user_id, -55)
        await self.give(-55, 30)
        await self.see(account_id=ACCOUNT)
        self.assertEqual(len(self.nest.asked), 1, "it is left alone for a while")
        self.nest.down, self.now = False, self.now + 61
        self.nest.players = [player(twitch=TWITCH_ID, kick=55)]
        self.assertEqual((await self.see()).user_id, TWITCH_ID)
        self.assertEqual(await self.credits(TWITCH_ID), 30)

        self.nest.down = True
        with mock.patch.object(identity, "utcnow", return_value=utcnow() + timedelta(days=2)):
            self.assertEqual((await self.see()).user_id, TWITCH_ID, "what was known stays")

    async def test_a_login_that_has_not_finished_is_no_answer(self):
        self.nest._auth = False
        await self.see(account_id=ACCOUNT)
        self.assertIsNone(self.identities.known(KICK_USER).checked_at)

    async def test_an_empty_answer_changes_nothing(self):
        await self.link()
        self.nest.players = []
        with mock.patch.object(identity, "utcnow", return_value=utcnow() + timedelta(days=2)):
            self.assertEqual((await self.see()).user_id, TWITCH_ID)

    async def test_the_unlinked_are_checked_again_soon_and_the_linked_later(self):
        self.nest.players = [player(kick=55)]
        await self.see(account_id=ACCOUNT)
        await self.see()
        self.assertEqual(len(self.nest.asked), 1)
        self.nest.players = [player(twitch=TWITCH_ID, kick=55)]
        later = utcnow() + timedelta(minutes=11)
        with mock.patch.object(identity, "utcnow", return_value=later):
            self.assertEqual((await self.see()).user_id, TWITCH_ID)
        with mock.patch.object(identity, "utcnow", return_value=later + timedelta(minutes=11)):
            asked = len(self.nest.asked)
            await self.see()
            self.assertEqual(len(self.nest.asked), asked)

    async def test_lookups_are_shared(self):
        self.nest.players = [player(twitch=TWITCH_ID, kick=55)]
        self.nest.gate = asyncio.Event()
        tasks = [asyncio.create_task(self.see(account_id=ACCOUNT, login="someone")) for _ in range(20)]
        while not self.nest.asked:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        self.nest.gate.set()
        self.assertEqual({i.user_id for i in await asyncio.gather(*tasks)}, {TWITCH_ID})
        self.assertEqual(len(self.nest.asked), 1)
        self.assertEqual(len(await self.rows(KickIdentity)), 1)

    async def test_a_slow_ravennest_does_not_hold_up_a_command(self):
        self.nest.players = [player(twitch=TWITCH_ID, kick=55)]
        self.nest.gate = asyncio.Event()
        with mock.patch.object(identity, "RESOLVE_WAIT", 0.05):
            self.assertEqual((await self.see(account_id=ACCOUNT)).user_id, -55)
        self.nest.gate.set()
        await asyncio.gather(*self.identities._checks.values())
        self.assertEqual(self.identities.known(KICK_USER).user_id, TWITCH_ID)

    async def test_from_another_event_loop(self):
        self.nest.players = [player(twitch=TWITCH_ID, kick=55)]
        found = []
        thread = threading.Thread(target=lambda: found.append(asyncio.run(self.see(account_id=ACCOUNT))))
        thread.start()
        while thread.is_alive():
            await asyncio.sleep(0.01)
        self.assertEqual(found[0].user_id, TWITCH_ID)

    async def test_it_is_all_known_after_a_restart(self):
        await self.see(login="someone")
        await self.link()
        credit_locks._aliases.clear()
        again = Identities(self.nest, self.session)
        await again.load()
        self.assertEqual(again.known(KICK_USER), self.identities.known(KICK_USER))
        self.assertEqual(identity.current_user_id(-55), "777")
        self.assertEqual(again.kick_id_for("777"), KICK_USER)
        self.assertEqual(again.by_login("SomeOne")[0].kick, KICK_USER)

    async def test_a_name_that_changed_hands(self):
        await self.see(login="someone")
        await self.see(KickId(56), login="someone")
        self.assertEqual([i.kick.value for i in self.identities.by_login("someone")], [56])

    async def test_a_sender_from_the_game_does_not_set_the_kick_name(self):
        self.nest.players = [player(kick=55)]
        self.identities.note_sender({
            "Platform": "kick", "PlatformId": "55", "Username": "accountname", "DisplayName": "KickName",
            "Color": "#112233", "Id": ACCOUNT,
        })
        await asyncio.gather(*self.identities._tasks)
        known = self.identities.known(KICK_USER)
        self.assertEqual((known.login, known.display_name, known.color), ("kicker", "KickName", "#112233"))
        for sender in ({"Platform": "twitch", "PlatformId": "9"}, {"Platform": "kick", "PlatformId": None}, {}):
            self.identities.note_sender(sender)
        self.assertEqual(self.identities._tasks, set())


class CharacterTests(DBCase):
    async def test_a_towns_characters_are_looked_up_once(self):
        self.nest.players = [player(kick=55), player(OTHER_ACCOUNT, OTHER_CHAR, twitch=TWITCH_ID)]
        await self.identities.start()
        with mock.patch.object(identity, "LOOKUP_GAP", 0):
            for _ in range(3):
                self.identities.note_characters([CHAR, OTHER_CHAR])
                await asyncio.sleep(0.2)
        self.assertEqual(sorted(self.nest.asked), [f"/Players/{CHAR}", f"/Players/{OTHER_CHAR}"])
        self.assertEqual({c.id: c.twitch_id for c in await self.rows(Character)}, {CHAR: -55, OTHER_CHAR: TWITCH_ID})

    async def test_a_character_tied_to_a_stranger_is_put_right(self):
        await self.add(User(twitch_id=55, name="stranger"), Character(id=CHAR, twitch_id=55))
        self.nest.players = [player(kick=55)]
        await self.identities.look_up_character(CHAR)
        self.assertEqual((await self.rows(Character))[0].twitch_id, -55)

    async def test_ravennest_down(self):
        self.nest.down = True
        self.assertFalse(await self.identities.look_up_character(CHAR))
        self.assertEqual(await self.rows(Character), [])


class MergeTests(DBCase):
    async def fill(self):
        """A row for the Kick user in every table with a user id, and one of a bystander."""
        old, now = "-55", datetime(2026, 12, 1)
        await self.see(login="someone")
        await self.give(-55, 30)
        await self.give(TWITCH_ID, 100)
        for who, n in ((old, 1), ("55", 2)):
            await self.add(
                ChatMessage(room_name="t", user_name="someone", content="hi", timestamp=now, user_id=who, message_id=f"m{n}"),
                ExchangeSession(id=f"EX-{n}", twitch_user_id=who, user_login="someone", channel_id="1",
                                direction="craft", status="done", created_at=now, updated_at=now),
                PendingExchangeDelivery(
                    session_id=f"EX-{n}", twitch_user_id=who, user_login="someone", channel_id="1", item_id="i",
                    item_name="I", count=1, kind="refund", created_at=now),
                Reminder(user_name="someone", user_id=who, channel_name="t", channel_id="1", description="d",
                         start_time=now, end_time=now),
                LootRecord(channel_id="1", event_id="e", source="raid", player_name="someone", user_id=who,
                           item_name="I", amount=1, found_at=now),
                AutoJoinRefund(twitch_id=who, char_id="x", channel_id="1", kind="raid", coins=5, timestamp=now),
                AutoJoinRefundClaim(twitch_id=who, channel_id="1", coins=5, timestamp=now),
                AiHelpTrustedUser(login=f"kick:u{n}", user_id=who),
                CommandBan(login="someone", platform="kick", user_id=who, target="stock"),
                KickRedemption(id=f"R{n}", channel_id="1", reward_id="W", title="t", cost=1, user_id=who,
                               login="someone", display_name="Someone", redeemed_at=now, state="queued", updated_at=now),
                Character(id=f"char{n}", twitch_id=int(who)),
                UserCreditIdleEarn(char_id=f"char{n}", total_time=50),
            )

    async def test_every_table(self):
        await self.fill()
        await self.link()
        self.assertEqual((await self.raw_credits(-55), await self.raw_credits(TWITCH_ID)), (0, 130))
        for column in (*db_identity.MOVED_COLUMNS, CommandBan.user_id):
            async with self.session() as session:
                ids = sorted((await session.execute(select(column))).scalars())
            self.assertEqual(ids, ["55", "777"], column)
        self.assertEqual(
            {c.id: c.twitch_id for c in await self.rows(Character)}, {"char1": TWITCH_ID, "char2": 55, CHAR: TWITCH_ID})
        self.assertEqual(await self.rows(User, User.twitch_id == -55), [])
        self.assertEqual((await self.rows(User, User.twitch_id == TWITCH_ID))[0].name, "person")
        change, = await self.rows(IdentityChange)
        self.assertEqual((change.kick_id, change.old_id, change.new_id), (55, -55, TWITCH_ID))
        last = self.changes[-1]
        self.assertEqual((last.old_id, last.new_id, last.merged), (-55, TWITCH_ID, True))

    def test_every_column_with_a_user_id_has_been_decided(self):
        """A new table with a user id has to be merged, or to be written down here."""
        moved = {(c.class_.__tablename__, c.key) for c in db_identity.MOVED_COLUMNS} | {
            ("users", "twitch_id"), ("characters", "twitch_id"), ("user_credits", "user_id"),
            ("user_credit_transaction", "user_id"), ("ai_help_user_preferences", "user_id"),
            ("command_bans", "user_id"), ("kick_identities", "user_id"),
        }
        kept = {
            ("sender_data", "user_id"),  # a Ravenfall account id
            ("twitch_auth", "user_id"), ("kick_auth", "user_id"),  # logins of the bot and streamers
            ("control_logs", "user_id"), ("control_logs", "sender_id"),  # who it was then
            ("control_banned_users", "user_id"), ("ai_help_banned_users", "user_id"),  # old, emptied at startup
            ("helper_accounts", "twitch_id"), ("helper_characters", "twitch_id"),  # the owner's Twitch accounts
            ("helper_leavers", "twitch_id"),
        }
        found = {
            (table.name, column.name) for table in Base.metadata.tables.values() for column in table.columns
            if column.name in ("twitch_id", "user_id", "twitch_user_id", "sender_id", "author_id", "requester_id")
        }
        self.assertEqual(found - moved - kept, set())

    async def test_the_history_adds_up(self):
        await self.fill()
        await self.link()
        async with self.session() as session:
            sums = dict((await session.execute(
                select(UserCreditTransaction.user_id, func.sum(UserCreditTransaction.credits))
                .group_by(UserCreditTransaction.user_id)
            )).all())
        self.assertEqual(sums, {-55: 0, TWITCH_ID: 130})

    async def test_twice_is_once(self):
        await self.give(-55, 30)
        await self.see()
        for _ in range(3):
            await self.link()
        async with self.session() as session:
            self.assertEqual(await db_identity.merge_user(session, -55, TWITCH_ID, db_identity.BanChanges()), 0)
        self.assertEqual(await self.credits(TWITCH_ID), 30)
        self.assertEqual(len(await self.rows(IdentityChange)), 1)

    async def test_a_crash_midway_leaves_everything_as_it_was(self):
        await self.fill()
        for step in ("_move_credits", "_move_preferences", "_give_bans"):
            with mock.patch.object(db_identity, step, side_effect=RuntimeError("crash")):
                with self.assertRaises(RuntimeError):
                    await self.link()
            self.assertEqual((await self.raw_credits(-55), await self.raw_credits(TWITCH_ID)), (30, 100), step)
            self.assertEqual(self.identities.known(KICK_USER).user_id, -55)
            self.assertEqual(len(await self.rows(IdentityChange)), 0)
            self.assertEqual(identity.current_user_id(-55), "-55")
        await self.link()
        self.assertEqual(await self.raw_credits(TWITCH_ID), 130)

    async def test_the_old_id_leads_to_the_new_one(self):
        await self.see()
        await self.link()
        await self.give(-55, 12)
        self.assertEqual((await self.credits(-55), await self.raw_credits(-55)), (12, 0))
        self.assertEqual(await self.raw_credits(TWITCH_ID), 12)

    async def test_credits_given_during_a_merge_are_not_lost(self):
        await self.see()
        await self.give(-55, 10)
        await self.give(TWITCH_ID, 10)

        async def giver(user_id):
            for _ in range(25):
                await self.give(user_id, 1)

        await asyncio.gather(giver(-55), giver(TWITCH_ID), self.link(), giver(-55))
        self.assertEqual((await self.raw_credits(-55), await self.raw_credits(TWITCH_ID)), (0, 95))

    async def test_a_purchase_under_way_holds_the_merge_back(self):
        await self.see()
        await self.give(-55, 10)
        async with credit_locks[-55] as user_id:
            await self.link()
            self.assertEqual(self.identities.known(KICK_USER).user_id, -55)
            await self.give(user_id, -10)
        await self.link()
        self.assertEqual((await self.credits(TWITCH_ID), await self.raw_credits(-55)), (0, 0))

    async def test_one_waiting_for_the_lock_gets_the_new_id(self):
        await self.see()
        await self.give(-55, 10)
        async with credit_locks["-55"] as user_id:
            self.assertEqual(user_id, "-55")
        await self.link()
        async with credit_locks["-55"] as user_id:
            self.assertEqual(user_id, "777")
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(credit_locks[TWITCH_ID].__aenter__(), 0.05)

    async def test_preferences_with_the_same_key(self):
        old, new = datetime(2026, 1, 1), datetime(2026, 2, 1)
        await self.see()
        await self.add(*(
            AiHelpUserPreference(user_id=who, key=key, key_norm=key, value=value, created_at=at, updated_at=at)
            for who, key, value, at in (
                ("-55", "a", "kick, newer", new), ("777", "a", "twitch, older", old),
                ("-55", "b", "kick, older", old), ("777", "b", "twitch, newer", new), ("-55", "c", "only kick", old),
            )
        ))
        await self.link()
        rows = await self.rows(AiHelpUserPreference)
        self.assertEqual({r.user_id for r in rows}, {"777"})
        self.assertEqual({r.key: r.value for r in rows}, {"a": "kick, newer", "b": "twitch, newer", "c": "only kick"})

    async def test_what_is_written_late_to_the_old_id_is_collected(self):
        await self.see()
        await self.link()
        await self.add(Reminder(user_name="s", user_id="-55", channel_name="t", channel_id="1", description="d",
                                start_time=utcnow(), end_time=utcnow()), UserCredits(user_id=-55, credits=4))
        with mock.patch.object(identity, "utcnow", return_value=utcnow() + timedelta(hours=2)):
            await self.see()
        self.assertEqual((await self.rows(Reminder))[0].user_id, "777")
        self.assertEqual(await self.raw_credits(TWITCH_ID), 4)

    async def test_only_a_negative_id_merges_into_a_twitch_one(self):
        async with self.session() as session:
            for old, new in ((55, 777), (-55, -56), (-55, 0)):
                with self.assertRaises(ValueError):
                    await db_identity.merge_user(session, old, new, db_identity.BanChanges())


class AbuseTests(DBCase):
    """Linking, unlinking and linking to somebody else gives nobody credits that aren't theirs."""

    async def total(self):
        return sum(r.credits for r in await self.rows(UserCredits))

    async def test_unlinking(self):
        await self.see()
        await self.give(-55, 30)
        await self.link()
        await self.link(kick=None)  # RavenNest shows the account without the Kick login
        found = self.identities.known(KICK_USER)
        self.assertEqual((found.user_id, found.account_id), (-55, None))
        self.assertEqual((await self.credits(-55), await self.credits(TWITCH_ID)), (0, 30))
        await self.give(-55, 5)
        self.assertEqual((await self.credits(-55), await self.credits(TWITCH_ID)), (5, 30))

        await self.link()
        self.assertEqual((await self.credits(TWITCH_ID), await self.total()), (35, 35))

    async def test_linking_to_another_account(self):
        await self.see()
        await self.give(-55, 30)
        await self.link()
        await self.link(twitch=888, account=OTHER_ACCOUNT, char=OTHER_CHAR)
        self.assertEqual(self.identities.known(KICK_USER).user_id, 888)
        self.assertEqual((await self.credits(TWITCH_ID), await self.credits(888), await self.total()), (30, 0, 30))

    async def test_a_second_kick_login_on_the_same_account(self):
        await self.see()
        await self.link()
        await self.give(TWITCH_ID, 40)
        await self.link(kick=KickId(56))
        self.assertEqual(self.identities.known(KickId(56)).user_id, TWITCH_ID)
        self.assertEqual(self.identities.known(KICK_USER).user_id, -55, "an account has one Kick login")
        self.assertEqual((await self.credits(-55), await self.total()), (0, 40))

    async def test_the_same_twitch_login_on_another_account(self):
        await self.see()
        await self.link()
        await self.link(kick=KickId(56), account=OTHER_ACCOUNT, char=OTHER_CHAR)
        self.assertEqual([self.identities.known(KickId(k)).user_id for k in (55, 56)], [-55, TWITCH_ID])

    async def test_a_late_answer_does_not_undo_a_newer_one(self):
        await self.link()
        old = Account.from_player(player(kick=55))
        await self.identities.apply(old, utcnow() - timedelta(minutes=5))
        self.assertEqual(self.identities.known(KICK_USER).user_id, TWITCH_ID)

    async def test_the_refund_limit_survives_linking_and_unlinking(self):
        now = utcnow()
        await self.see()
        await self.add(AutoJoinRefundClaim(twitch_id="-55", channel_id="1", coins=100, timestamp=now))
        await self.link()

        async def claimed(user_id):
            async with self.session() as session:
                return [c for _, c in await autojoinrefund._window_claims(session, user_id, now)]

        self.assertEqual(await claimed("777"), [100])
        await self.link(kick=None)
        self.assertEqual(await claimed("-55"), [100])
        await self.link(twitch=888, account=OTHER_ACCOUNT, char=OTHER_CHAR)
        self.assertEqual(await claimed("888"), [100])
        self.assertEqual(await claimed("999"), [])


class BanTests(DBCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bans = CommandBans(self.session)
        set_env(self, OWNER_TWITCH_ID="1", OWNER_KICK_ID="2", BOT_USER_ID="3", KICK_BOT_USER_ID="4",
                OWNER_TWITCH_USERNAME="owner")

    async def same_after_restart(self):
        again = CommandBans(self.session)
        await again.load()
        self.assertEqual(again.active(), self.bans.active())

    async def test_a_ban_follows_linking_unlinking_and_relinking(self):
        await self.see(login="someone")
        await self.bans.ban("someone", "-55", ["stock"])
        await self.link()
        self.assertTrue(self.bans.is_banned("person", TWITCH_ID, "stock"))
        await self.same_after_restart()
        await self.link(kick=None)
        self.assertTrue(self.bans.is_banned("someone", "-55", "stock", KICK))
        self.assertTrue(self.bans.is_banned("person", TWITCH_ID, "stock"))
        await self.link(twitch=888, account=OTHER_ACCOUNT, char=OTHER_CHAR)
        self.assertTrue(self.bans.is_banned("other", 888, "stock"))
        await self.same_after_restart()

    async def test_a_twitch_ban_catches_the_kick_account_when_it_links(self):
        await self.see(login="someone")
        await self.bans.ban("person", "777", [ALL_COMMANDS])
        await self.bans.ban("person2", None, ["loot"])
        await self.link()
        self.assertTrue(self.bans.is_banned("someone", self.identities.known(KICK_USER).user_id, "stock", KICK))
        await self.same_after_restart()

    async def test_a_twitch_ban_by_name_covers_the_linked_kick_user_and_stays(self):
        """RavenNest's name may be an old one, and somebody else's by now."""
        await self.bans.ban("person", None, ["loot"])
        for _ in range(2):
            await self.link()
            self.assertTrue(self.bans.is_banned("someone", TWITCH_ID, "loot", KICK))
            await self.link(kick=None)
        self.assertTrue(self.bans.is_banned("person", "9", "loot"))
        self.assertEqual(sorted(b.user_id or "" for b in self.bans.active()), ["", "-55", "777"])
        await self.same_after_restart()

    async def test_the_longest_of_two_bans_stays(self):
        soon = utcnow() + timedelta(hours=1)
        await self.see(login="someone")
        await self.bans.ban("someone", "-55", ["stock"], expires_at=soon)
        await self.bans.ban("someone", "-55", ["loot"])
        await self.bans.ban("person", "777", ["stock"])
        await self.bans.ban("person", "777", ["loot"], expires_at=soon)
        await self.link()
        self.assertEqual({b.target: b.expires_at for b in self.bans.active()}, {"stock": None, "loot": None})
        await self.same_after_restart()

    async def test_the_same_number_or_name_on_the_other_platform(self):
        await self.bans.ban("someone", "55", ["stock"])
        await self.bans.ban("ghost", None, ["stock"])
        self.assertFalse(self.bans.is_banned("someone", "-55", "stock"))
        self.assertFalse(self.bans.is_banned("ghost", "-9", "stock"))
        self.assertFalse(self.bans.is_banned("ghost", None, "stock", KICK))
        self.assertTrue(self.bans.is_banned("ghost", "9", "stock"))

    async def test_a_ban_by_kick_name_finds_its_user_later(self):
        await self.bans.ban("someone", None, ["stock"], platform=KICK)
        await self.see(login="Someone")
        self.assertTrue(self.bans.is_banned("renamed", "-55", "stock", KICK))
        await self.same_after_restart()

    async def test_the_owner_and_the_bot(self):
        for login, user_id, platform in (("x", "1", None), ("x", "-2", None), ("x", "3", None), ("x", "-4", None),
                                         ("owner", None, None)):
            with self.assertRaises(CommandError):
                await self.bans.ban(login, user_id, ["stock"], platform=platform)
        # The same numbers and the name, but somebody else's
        for login, user_id in (("x", "2"), ("y", "-1"), ("owner", "-9")):
            await self.bans.ban(login, user_id, ["stock"])
        self.assertEqual(len(self.bans.active()), 3)

    async def test_a_ban_for_an_id_that_was_just_merged(self):
        await self.see(login="someone")
        await self.link()
        await self.bans.ban("someone", "-55", ["stock"])
        self.assertEqual([b.user_id for b in self.bans.active()], ["777"])


class FindUserTests(DBCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.g_ctx = GlobalContext(command_bans=CommandBans(self.session))
        self.g_ctx.ravenfall_manager = SimpleNamespace(identities=self.identities)

    async def find(self, text, prefer=TWITCH):
        found = await find_user(self.g_ctx, text, prefer=prefer)
        return found.name, found.user_id

    async def test_without_twitch(self):
        await self.add(User(twitch_id=9, name="both"), User(twitch_id=10, name="reused"), User(twitch_id=11, name="reused"))
        await self.see(login="both")
        await self.see(KickId(56), login="onlykick")
        self.assertEqual(await self.find("@Both"), ("both", "9"))
        self.assertEqual(await self.find("both", KICK), ("both (Kick)", "-55"))
        self.assertEqual(await self.find("kick:both"), ("both (Kick)", "-55"))
        self.assertEqual(await self.find("twitch:both", KICK), ("both", "9"))
        self.assertEqual(await self.find("onlykick"), ("onlykick (Kick)", "-56"))
        self.assertEqual(await self.find("nobody"), ("nobody", None))
        self.assertEqual(await self.find("nobody", KICK), ("nobody (Kick)", None))
        self.assertEqual(await self.find("reused"), ("reused", None), "which of the two isn't clear")
        with self.assertRaises(CommandError):
            await self.find("both", None)
        for bad in ("no name!", "kick:no name", "kick:"):
            with self.assertRaises(CommandError):
                await self.find(bad)

    async def test_with_twitch_the_database_is_not_asked(self):
        async def get_users(logins):
            for login in logins:
                if login == "known":
                    yield SimpleNamespace(id="5")

        self.g_ctx.bot_twitch = SimpleNamespace(get_users=get_users)
        await self.add(User(twitch_id=9, name="renamed"))
        self.assertEqual(await self.find("known"), ("known", "5"))
        self.assertEqual(await self.find("renamed"), ("renamed", None))

    async def test_a_name_with_an_at_in_it(self):
        await self.see(login="@ravenfall")
        await self.see(KickId(56), login="ravenfall")
        self.assertEqual(await self.find("@ravenfall", KICK), ("@ravenfall (Kick)", "-55"))
        self.assertEqual(await self.find("ravenfall", KICK), ("ravenfall (Kick)", "-56"))


class LockTests(AsyncTestCase):
    async def test_one_at_a_time_across_loops(self):
        locks, inside, most = CreditLocks(), 0, 0

        async def use():
            nonlocal inside, most
            for _ in range(20):
                async with locks["5"]:
                    inside += 1
                    most = max(most, inside)
                    await asyncio.sleep(0.0005)
                    inside -= 1

        async def several():
            await asyncio.gather(*(use() for _ in range(3)))

        threads = [threading.Thread(target=lambda: asyncio.run(several())) for _ in range(3)]
        for t in threads:
            t.start()
        await asyncio.wait_for(asyncio.gather(*(asyncio.to_thread(t.join) for t in threads)), 30)
        self.assertEqual((most, inside, locks._entries), (1, 0, {}))

    async def test_waiters_follow_a_merge(self):
        locks = CreditLocks()
        order = []

        async def use(user_id):
            async with locks[user_id] as current:
                order.append(current)
                await asyncio.sleep(0)

        async with locks["-5"]:
            waiting = [asyncio.create_task(use("-5")) for _ in range(3)]
            await asyncio.sleep(0.01)
            locks.set_alias(-5, 9)
        await asyncio.wait_for(asyncio.gather(*waiting), 5)
        self.assertEqual(order, ["9"] * 3)
        self.assertEqual(locks._entries, {})

    async def test_a_cancelled_waiter(self):
        locks = CreditLocks()
        async with locks["5"]:
            tasks = [asyncio.create_task(locks["5"].__aenter__()) for _ in range(2)]
            await asyncio.sleep(0.01)
            tasks[0].cancel()
        self.assertEqual(await asyncio.wait_for(tasks[1], 5), "5")

    async def test_pins_and_locks_keep_an_id(self):
        locks = CreditLocks()
        key = locks.pin("5")
        with locks.frozen(5, 6) as free:
            self.assertFalse(free)
        async with locks["5"]:
            pass
        locks.unpin(key)
        with locks.frozen(5, 6) as free:
            self.assertTrue(free)
        self.assertEqual(locks._entries, {})


if __name__ == "__main__":
    unittest.main()
