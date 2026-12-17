"""Command bans (bot/commands/bans.py), their check in the dispatcher and the chat
commands `!cmdban`, `!cmdunban` and `!cmdbans` (bot/cogs/command_bans.py)."""

import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot.cogs import command_bans as cog_module
from bot.cogs.command_bans import CommandBansCog
from bot.cogs.tower_vote import TowerVoteCog
from bot.commands.bans import ALL_COMMANDS, CommandBans, utcnow
from bot.commands.cog import Cog
from bot.commands.decorators import command, on_message
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import Dispatcher, EventSource, Prefixes, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import TwitchMessageEvent
from bot.commands.exceptions import CommandError
from bot.commands.global_context import GlobalContext
from bot.towervote import TowerVoteKind
from database import models
from tests.async_case import AsyncTestCase
from tests.test_channel_bugfixes import set_env

ADMIN = {UserRole.ADMINISTRATOR, UserRole.USER}


class SampleCog(Cog):
    """A few commands shaped like the bot's own."""

    def __init__(self, event_manager):
        super().__init__(event_manager)
        self.runs: list[str] = []

    @command(name="stock", aliases=["st"])
    async def stock(self, ctx, text: str = ""):
        self.runs.append("stock")

    @command(name="stock all", aliases=["allstock"])
    async def stock_all(self, ctx):
        self.runs.append("stock all")

    @command(name="stocks")
    async def stocks(self, ctx):
        self.runs.append("stocks")

    @command(name="mult")
    async def mult(self, ctx):
        self.runs.append("mult")

    @command(name="multiplier", aliases=["mult"], prefixes=Prefixes.HELPER)
    async def multiplier(self, ctx):
        self.runs.append("multiplier")

    @on_message(lambda e: e.text == "?shortcut")
    async def shortcut(self, ctx, _result):
        await self.event_manager.execute_text("stock", ctx)


class BansCase(AsyncTestCase):
    async def asyncSetUp(self):
        set_env(self, BOT_USER_ID="999", OWNER_TWITCH_ID="1", OWNER_TWITCH_USERNAME="owner")
        self.engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.run_sync(models.Base.metadata.create_all)

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(self.engine) as session:
                yield session
                await session.commit()

        self.session = session_factory
        self.bans = CommandBans(session_factory)

    async def reloaded(self) -> CommandBans:
        """The list as the next start of the bot would load it."""
        bans = CommandBans(self.session)
        await bans.load()
        return bans

    async def count(self, table) -> int:
        async with self.session() as session:
            return (await session.execute(select(func.count()).select_from(table))).scalar_one()


class ListTests(BansCase):
    async def test_a_ban_covers_subcommands_but_not_the_parent(self):
        await self.bans.ban("bob", "5", ["stock"])
        await self.bans.ban("eve", "6", ["stock all"])
        self.assertTrue(self.bans.is_banned("bob", "5", "stock"))
        self.assertTrue(self.bans.is_banned("bob", "5", "stock all"))
        self.assertFalse(self.bans.is_banned("bob", "5", "stocks"))
        self.assertTrue(self.bans.is_banned("eve", "6", "stock all"))
        self.assertFalse(self.bans.is_banned("eve", "6", "stock"))

    async def test_users_match_by_id_and_by_login_without_one(self):
        await self.bans.ban("bob", "5", ["stock"])
        await self.bans.ban("Ghost", None, ["stock"])
        self.assertTrue(self.bans.is_banned("renamed", "5", "stock"))
        self.assertFalse(self.bans.is_banned("bob", "6", "stock"), "someone else took the name")
        self.assertTrue(self.bans.is_banned("ghost", "7", "stock"))

    async def test_bans_end_and_are_deleted_at_the_next_start(self):
        await self.bans.ban("bob", "5", ["stock"], expires_at=utcnow() + timedelta(hours=1))
        self.assertTrue(self.bans.is_banned("bob", "5", "stock"))
        later = utcnow() + timedelta(hours=2)
        with mock.patch("bot.commands.bans.utcnow", lambda: later):
            self.assertFalse(self.bans.is_banned("bob", "5", "stock"))
            self.assertEqual(self.bans.active(), [])
            self.assertEqual((await self.reloaded()).active(), [])
        self.assertEqual(await self.count(models.CommandBan), 0)

    async def test_a_new_ban_replaces_the_old_one_and_keeps_a_known_id(self):
        await self.bans.ban("bob", "5", ["stock", "loot"], expires_at=utcnow() + timedelta(hours=1))
        await self.bans.ban("bob", None, ["stock"], reason="again")
        for bans in (self.bans, await self.reloaded()):
            stock, = [b for b in bans.active() if b.target == "stock"]
            self.assertEqual((stock.user_id, stock.reason, stock.expires_at), ("5", "again", None))
            self.assertEqual(len(bans.active()), 2)

    async def test_the_bot_and_its_owner_cannot_be_banned(self):
        for login, user_id in (("bot", "999"), ("renamed_owner", "1"), ("Owner", None)):
            with self.assertRaises(CommandError):
                await self.bans.ban(login, user_id, [ALL_COMMANDS])
        self.assertEqual(self.bans.active(), [])

    async def test_unban_finds_a_renamed_user_by_either_name(self):
        for name, user_id in (("newname", "5"), ("bob", None), ("bob", "6")):
            await self.bans.ban("bob", "5", ["stock"])
            self.assertEqual(len(await self.bans.unban(name, user_id)), 1)
            self.assertEqual((await self.reloaded()).active(), [])

    async def test_the_old_bans_move_once(self):
        added = datetime(2026, 1, 2, 3, 4)
        async with self.session() as session:
            session.add(models.ControlBannedUser(login="bob", user_id="5", added_by="admin", added_at=added))
            session.add(models.ControlBannedUser(login="eve", user_id=None))
            session.add(models.AiHelpBannedUser(login="bob", user_id="5"))
        bans = await self.reloaded()
        self.assertEqual(
            [(b.login, b.user_id, b.target, b.added_by) for b in bans.active()],
            [("bob", "5", "ask", None), ("bob", "5", "control", "admin"), ("eve", None, "control", None)],
        )
        self.assertEqual(await self.count(models.ControlBannedUser), 0)
        self.assertEqual(await self.count(models.AiHelpBannedUser), 0)

        await bans.unban("bob", "5")
        self.assertEqual([b.login for b in (await self.reloaded()).active()], ["eve"])


class ChatTests(BansCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ids = {"bob": "5", "eve": "6", "owner": "1"}

        async def get_users(logins):
            for login in logins:
                if login in self.ids:
                    yield SimpleNamespace(id=self.ids[login])

        self.global_ctx = GlobalContext(
            bot_twitch=SimpleNamespace(get_users=get_users), command_bans=self.bans,
        )
        self.event_manager = EventManager(self.global_ctx)
        self.event_manager.add_dispatcher(CommandDispatcher("!", Dispatcher.Command))
        self.event_manager.add_dispatcher(CommandDispatcher("?", Dispatcher.HelperCommand))
        await self.event_manager.add_cog(SampleCog)
        await self.event_manager.add_cog(CommandBansCog)
        self.sample: SampleCog = self.event_manager.cogs["SampleCog"]

    async def say(self, text, user="bob", roles=(UserRole.USER,)) -> list[str]:
        chat = mock.AsyncMock()
        await self.event_manager.process_event(TwitchMessageEvent(
            platform=EventSource.Twitch, data=mock.Mock(), text=text, id="m1",
            author_login=user, author_name=user, author_id=self.ids.get(user, f"id-{user}"),
            author_roles=set(roles), room_name="town1", room_id="100", bot_user_login="bot",
            bot_user_name="bot", bot_user_id="999", bot_twitch=mock.Mock(), channel_twitch=None, twitch_chat=chat,
        ))
        return [call.args[1] for call in chat.send_message.call_args_list]

    async def admin(self, text) -> str:
        reply, = await self.say(text, user="admin", roles=ADMIN)
        return reply

    async def test_a_ban_by_alias_stops_every_name_of_the_command(self):
        self.assertEqual(await self.admin("!cmdban @Bob !st"), "bob can no longer use !stock.")
        self.assertEqual(await self.say("!stock"), ["You can't use !stock."])
        for text in ("!st", "!STOCK all", "!allstock", "?shortcut"):
            self.assertEqual(await self.say(text), [], "said at most once a minute")
        self.assertEqual(self.sample.runs, [])
        await self.say("!stocks")
        await self.say("!stock", user="eve")
        self.assertEqual(self.sample.runs, ["stocks", "stock"])

    async def test_a_name_on_both_prefixes_bans_both(self):
        self.assertEqual(await self.admin("!cmdban bob mult"), "bob can no longer use !mult, ?multiplier.")
        await self.say("!mult")
        await self.say("?mult")
        self.assertEqual(self.sample.runs, [])

    async def test_several_commands_for_a_while_with_a_reason(self):
        reply = await self.admin('!cmdban bob stock all, stocks --for=7d --reason="too much spam"')
        self.assertRegex(reply, r"^bob can no longer use !stock all, !stocks until \d\d \w+ \d{4} \d\d:\d\d UTC\.$")
        self.assertRegex((await self.say("!stocks"))[0], r"^You can't use !stocks for another 6 days 23 hrs\.$")
        await self.say("!stock")
        self.assertEqual(self.sample.runs, ["stock"])
        self.assertEqual(
            await self.admin("!cmdbans bob"),
            "bob is banned from !stock all (6 days 23 hrs left, by admin: too much spam); "
            "!stocks (6 days 23 hrs left, by admin: too much spam)",
        )

    async def test_all_commands(self):
        self.assertEqual(await self.admin("!cmdban bob all"), "bob can no longer use every command.")
        self.assertEqual(await self.say("?multiplier"), ["You can't use this bot's commands."])
        self.assertEqual(await self.say("hello"), [])
        self.assertEqual(self.sample.runs, [])

    async def test_bad_bans_change_nothing(self):
        for text, expected in (
            ("!cmdban bob stock, raid", "❌ The bot has no command called 'raid'"),
            ("!cmdban bob ,", "❌ Name the commands, separated by commas, or say all"),
            ("!cmdban bob stock --for=soon", "❌ 'soon' is not a duration, try 12h, 7d or 2w"),
            ("!cmdban bob stock --for=99999999999d", "❌ '99999999999d' is not a duration, try 12h, 7d or 2w"),
            ("!cmdban not-a-name! stock", "❌ 'not-a-name!' is not a Twitch username"),
            ("!cmdban owner stock", "❌ owner can't be banned."),
        ):
            self.assertEqual(await self.admin(text), expected)
        self.assertEqual(self.bans.active(), [])

    async def test_only_admins(self):
        for text in ("!cmdban eve stock", "!cmdunban eve", "!cmdbans"):
            await self.say(text, roles=(UserRole.MODERATOR, UserRole.USER))
        self.assertEqual(self.bans.active(), [])

    async def test_an_unknown_account_is_banned_by_name(self):
        self.assertEqual(
            await self.admin("!cmdban ghost stock"),
            "ghost can no longer use !stock. Twitch didn't find that account, so the ban goes by name only.",
        )
        self.assertEqual(await self.say("!stock", user="ghost"), ["You can't use !stock."])

    async def test_unban(self):
        await self.admin("!cmdban bob stock, stocks, mult")
        self.assertEqual(
            await self.admin("!cmdunban bob stocks, stock all"),
            "bob can use !stocks again. bob still can't use !stock all: the ban is from !stock.",
        )
        self.assertEqual(await self.admin("!cmdunban bob stocks"), "bob was not banned from !stocks.")
        self.assertEqual(await self.admin("!cmdunban bob"), "bob can use !mult, ?multiplier, !stock again.")
        self.assertEqual(await self.admin("!cmdunban bob all"), "bob has no command bans.")
        await self.say("!stock")
        self.assertEqual(self.sample.runs, ["stock"])

    async def test_the_list(self):
        self.assertEqual(await self.admin("!cmdbans"), "No one is banned from any command.")
        self.assertEqual(await self.admin("!cmdbans bob"), "bob has no command bans.")
        await self.admin("!cmdban bob stock, stocks")
        await self.admin("!cmdban eve all")
        self.assertEqual(await self.admin("!cmdbans"), "Command bans: bob: !stock, !stocks; eve: every command")

        for i in range(60):
            await self.bans.ban(f"user{i:02}", str(100 + i), ["stock"], added_by="admin")
        upload = mock.AsyncMock(return_value="https://bin/1")
        with mock.patch.object(cog_module, "upload_to_bin", upload):
            reply = await self.admin("!cmdbans")
        self.assertTrue(reply.startswith("Command bans (62 users): bob, eve, user00"), reply)
        self.assertTrue(reply.endswith(" and 52 more ✦ https://bin/1"), reply)
        self.assertIn("\nuser59\n  !stock (by admin)", upload.await_args.args[0])


class TowerBallotTests(BansCase):
    async def test_a_ban_from_the_vote_command_drops_the_ballot(self):
        town = SimpleNamespace(channel_id="100", channel_name="town1")
        global_ctx = GlobalContext(command_bans=self.bans)
        global_ctx.ravenfall_manager = SimpleNamespace(get_channel=lambda **_: town)
        event_manager = EventManager(global_ctx)
        event_manager.add_dispatcher(CommandDispatcher())
        await event_manager.add_cog(TowerVoteCog)
        cog: TowerVoteCog = event_manager.cogs["TowerVoteCog"]
        vote = cog._votes(town).open(TowerVoteKind.RUSH_STOP, "1", "alice", "m1", now=0)
        await self.bans.ban("bob", "5", ["towerrushstop"])
        await self.bans.ban("eve", "6", ["towerrestart"])
        for user, user_id in (("bob", "5"), ("eve", "6")):
            await event_manager.process_event(TwitchMessageEvent(
                platform=EventSource.Twitch, data=mock.Mock(), text="no", id="m2", author_login=user,
                author_name=user, author_id=user_id, author_roles={UserRole.USER}, room_name="town1",
                room_id="100", bot_user_login="bot", bot_user_name="bot", bot_user_id="999",
                bot_twitch=mock.Mock(), channel_twitch=None, twitch_chat=mock.AsyncMock(),
            ))
        self.assertEqual(vote.tally(), (1, 1))


if __name__ == "__main__":
    unittest.main()
