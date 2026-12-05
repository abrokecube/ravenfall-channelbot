"""Run with: python -m unittest tests.test_command_framework"""

import unittest
from unittest import mock

from bot.commands.checks import HasRole, TwitchOnly
from bot.commands.cog import Cog
from bot.commands.cooldown import Cooldown
from bot.commands.decorators import checks, command, parameter
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import BucketType, Dispatcher, Prefixes, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import CommandEvent, MessageEvent, TwitchMessageEvent
from bot.commands.exceptions import ArgumentConversionError, UnknownFlagError
from bot.commands.global_context import GlobalContext
from bot.commands.listeners import CommandListener
from bot.commands.command_parser import CommandArgs
from tests.async_case import AsyncTestCase


def make_message(user: str = "user1", room: str = "room1") -> MessageEvent:
    return MessageEvent(
        data={},
        text="!test",
        id="message",
        author_login=user,
        author_name=user,
        author_id=user,
        author_roles={UserRole.USER},
        room_name=room,
        room_id=room,
        room_capabilities=None,
        bot_user_login="bot",
        bot_user_name="bot",
        bot_user_id="bot",
    )


def make_command(user: str = "user1", room: str = "room1") -> CommandEvent:
    return CommandEvent(
        message=make_message(user, room),
        prefix="!",
        invoked_with="test",
        parsed_args=None,
        parameters_text="",
    )


def use(cooldown: Cooldown, event) -> None:
    assert cooldown.get_retry_after(event) <= 0
    cooldown.update_rate_limit(event)


def make_twitch_message(channel_twitch) -> TwitchMessageEvent:
    return TwitchMessageEvent(
        data=mock.Mock(),
        text="!test",
        id="message",
        author_login="user1",
        author_name="user1",
        author_id="user1",
        author_roles={UserRole.USER},
        room_name="room1",
        room_id="room1",
        bot_user_login="bot",
        bot_user_name="bot",
        bot_user_id="bot",
        bot_twitch=mock.Mock(),
        channel_twitch=channel_twitch,
        twitch_chat=mock.AsyncMock(),
    )


class TwitchSending(AsyncTestCase):
    async def test_channel_without_its_own_client_uses_irc_quietly(self):
        event = make_twitch_message(None)
        with self.assertNoLogs("bot.commands.events", "WARNING"):
            await event.send("hello")
        event.twitch_chat.send_message.assert_awaited_once_with("room1", "hello", None)

    async def test_http_comes_first_when_the_channel_has_a_client(self):
        event = make_twitch_message(mock.AsyncMock())
        await event.send("hello")
        event.channel_twitch.send_chat_message.assert_awaited_once()
        event.twitch_chat.send_message.assert_not_awaited()

    async def test_failed_http_falls_back_to_irc(self):
        event = make_twitch_message(mock.AsyncMock())
        event.channel_twitch.send_chat_message.side_effect = RuntimeError
        with self.assertLogs("bot.commands.events", "WARNING"):
            await event.send("hello")
        event.twitch_chat.send_message.assert_awaited_once()


class CooldownBuckets(unittest.TestCase):
    def test_user_bucket_is_per_user(self):
        cooldown = Cooldown(1, 60, BucketType.USER)
        use(cooldown, make_command(user="user1"))
        self.assertGreater(cooldown.get_retry_after(make_command(user="user1", room="room2")), 0)
        self.assertEqual(cooldown.get_retry_after(make_command(user="user2")), 0)

    def test_channel_bucket_is_per_channel(self):
        cooldown = Cooldown(1, 60, BucketType.CHANNEL)
        use(cooldown, make_command(room="room1"))
        self.assertGreater(cooldown.get_retry_after(make_command(user="user2", room="room1")), 0)
        self.assertEqual(cooldown.get_retry_after(make_command(room="room2")), 0)

    def test_guild_bucket_is_per_channel(self):
        cooldown = Cooldown(1, 60, BucketType.GUILD)
        use(cooldown, make_command(room="room1"))
        self.assertEqual(cooldown.get_retry_after(make_command(room="room2")), 0)

    def test_global_bucket_is_shared(self):
        cooldown = Cooldown(1, 60, BucketType.GLOBAL)
        use(cooldown, make_command(user="user1", room="room1"))
        self.assertGreater(cooldown.get_retry_after(make_command(user="user2", room="room2")), 0)

    def test_several_buckets_must_all_match(self):
        cooldown = Cooldown(1, 60, [BucketType.USER, BucketType.CHANNEL])
        use(cooldown, make_command(user="user1", room="room1"))
        self.assertGreater(cooldown.get_retry_after(make_command(user="user1", room="room1")), 0)
        self.assertEqual(cooldown.get_retry_after(make_command(user="user2", room="room1")), 0)
        self.assertEqual(cooldown.get_retry_after(make_command(user="user1", room="room2")), 0)

    def test_message_and_command_events_share_a_bucket(self):
        cooldown = Cooldown(1, 60, BucketType.USER)
        use(cooldown, make_message())
        self.assertGreater(cooldown.get_retry_after(make_command()), 0)


class StackedChecks(unittest.TestCase):
    def test_stacked_checks_are_all_kept(self):
        first = HasRole(UserRole.MODERATOR)
        second = TwitchOnly()

        @checks(first)
        @checks(second)
        async def command(ctx):
            pass

        self.assertCountEqual(command._listener_command_checks, [first, second])


class UnionAnnotationParsing(AsyncTestCase):
    async def test_pep604_optional_union_unwraps_inner_type(self) -> None:
        received: dict[str, object] = {}

        async def sample(g_ctx, ctx: CommandEvent, name: str | None = None, count: int | None = None) -> None:
            received["name"] = name
            received["count"] = count

        listener = CommandListener(sample)
        self.assertIs(listener.parameters_map["name"].annotation, str)
        self.assertTrue(listener.parameters_map["name"].is_optional)
        self.assertIs(listener.parameters_map["count"].annotation, int)
        self.assertTrue(listener.parameters_map["count"].is_optional)

        event = make_command()
        event.parsed_args = CommandArgs("ask 42")
        await listener.invoke(None, event)

        self.assertEqual(received, {"name": "ask", "count": 42})

    async def test_unconvertible_union_raises_argument_conversion_error(self) -> None:
        async def sample(g_ctx, ctx: CommandEvent, value: int | str) -> None:
            pass

        listener = CommandListener(sample)
        event = make_command()
        event.parsed_args = CommandArgs("abc")

        with self.assertRaises(ArgumentConversionError) as ctx_err:
            await listener.invoke(None, event)

        self.assertIn("int | str", str(ctx_err.exception))


ASK_COMPUTE = (
    "compute min_value=1; max_value=6; forced = 0.015; # ran>0.985 -> ran=1\\n# max possible roll:\\n"
    "best = max(min_value, 1*max_value); f'Damage reduction enchant roll: 1-6%, "
    "max hit = {best}% (guaranteed max on ~1.5% of rolls)'"
)


class CommandPrefixes(AsyncTestCase):
    """The `!` and `?` command dispatchers, and cog-level defaults."""

    async def asyncSetUp(self) -> None:
        self.g_ctx = GlobalContext()
        self.event_manager = EventManager(self.g_ctx)
        self.bot_dispatcher = CommandDispatcher(prefix="!", dispatcher_id=Dispatcher.Command)
        self.helper_dispatcher = CommandDispatcher(prefix="?", dispatcher_id=Dispatcher.HelperCommand)
        self.event_manager.add_dispatcher(self.bot_dispatcher)
        self.event_manager.add_dispatcher(self.helper_dispatcher)

    def message(self, text: str) -> MessageEvent:
        event = make_message()
        event.text = text
        event.reply = mock.AsyncMock()
        return event

    async def test_same_name_on_both_dispatchers_does_not_clash(self) -> None:
        calls: list[str] = []

        class ClashCog(Cog):
            @command(name="character")
            async def character(self, ctx: CommandEvent) -> None:
                calls.append("bot")

            @command(name="character", prefixes=Prefixes.HELPER)
            async def helper_character(self, ctx: CommandEvent) -> None:
                calls.append("helper")

        await self.event_manager.add_cog(ClashCog)

        self.assertEqual(self.bot_dispatcher.listeners["character"]._id, "character")
        self.assertEqual(self.helper_dispatcher.listeners["character"]._id, "character")

        await self.event_manager.process_event(self.message("!character"))
        await self.event_manager.process_event(self.message("?character"))
        self.assertEqual(calls, ["bot", "helper"])

    async def test_prefixes_do_not_cross_over(self) -> None:
        calls: list[str] = []

        class PrefixCog(Cog):
            @command(name="onlybot")
            async def onlybot(self, ctx: CommandEvent) -> None:
                calls.append("bot")

            @command(name="onlyhelper", prefixes=Prefixes.HELPER)
            async def onlyhelper(self, ctx: CommandEvent) -> None:
                calls.append("helper")

        await self.event_manager.add_cog(PrefixCog)

        await self.event_manager.process_event(self.message("?onlybot"))
        await self.event_manager.process_event(self.message("!onlyhelper"))
        self.assertEqual(calls, [])

        await self.event_manager.process_event(self.message("!onlybot"))
        await self.event_manager.process_event(self.message("?onlyhelper"))
        self.assertEqual(calls, ["bot", "helper"])

    async def test_both_prefix_command_runs_once_per_message(self) -> None:
        calls: list[str] = []

        class BothCog(Cog):
            @command(name="remind", prefixes=Prefixes.BOTH)
            async def remind(self, ctx: CommandEvent) -> None:
                calls.append(ctx.prefix)

        await self.event_manager.add_cog(BothCog)

        # Same listener, so the cooldown state is shared.
        bot_listener = self.bot_dispatcher.listeners["remind"]
        helper_listener = self.helper_dispatcher.listeners["remind"]
        self.assertIs(bot_listener, helper_listener)

        await self.event_manager.process_event(self.message("!remind"))
        self.assertEqual(calls, ["!"])

        await self.event_manager.process_event(self.message("?remind"))
        self.assertEqual(calls, ["!", "?"])

    async def test_default_dispatcher_keeps_commands_on_bot_prefix(self) -> None:
        class DefaultCog(Cog):
            @command(name="plain")
            async def plain(self, ctx: CommandEvent) -> None:
                pass

        await self.event_manager.add_cog(DefaultCog)

        self.assertIn("plain", self.bot_dispatcher.listeners)
        self.assertNotIn("plain", self.helper_dispatcher.listeners)

    async def test_cog_level_default_dispatchers(self) -> None:
        calls: list[str] = []

        class HelperCog(Cog):
            default_dispatchers = Prefixes.HELPER

            @command(name="ported")
            async def ported(self, ctx: CommandEvent) -> None:
                calls.append(ctx.prefix)

            @command(name="shared", prefixes=Prefixes.BOTH)
            async def shared(self, ctx: CommandEvent) -> None:
                calls.append("shared" + ctx.prefix)

        await self.event_manager.add_cog(HelperCog)

        self.assertIn("ported", self.helper_dispatcher.listeners)
        self.assertNotIn("ported", self.bot_dispatcher.listeners)
        self.assertIn("shared", self.bot_dispatcher.listeners)
        self.assertIn("shared", self.helper_dispatcher.listeners)

        await self.event_manager.process_event(self.message("?ported"))
        self.assertEqual(calls, ["?"])

    async def test_cog_level_both_default_dispatchers(self) -> None:
        class BothCog(Cog):
            default_dispatchers = Prefixes.BOTH

            @command(name="everywhere")
            async def everywhere(self, ctx: CommandEvent) -> None:
                pass

        await self.event_manager.add_cog(BothCog)

        self.assertIn("everywhere", self.bot_dispatcher.listeners)
        self.assertIn("everywhere", self.helper_dispatcher.listeners)

    async def test_usage_text_shows_the_prefix_actually_used(self) -> None:
        class PrefixCog(Cog):
            @command(name="witharg", prefixes=Prefixes.BOTH)
            @parameter("target")
            async def witharg(self, ctx: CommandEvent, target: str) -> None:
                raise NotImplementedError("boom")

        await self.event_manager.add_cog(PrefixCog)

        # A missing argument's usage text shows the prefix the message used.
        event = self.message("?witharg")
        await self.helper_dispatcher.dispatch(self.g_ctx, event)
        reply = event.reply.await_args.args[0]
        self.assertIn("Usage: ?witharg", reply)
        self.assertNotIn("!witharg", reply)

        event = self.message("!witharg")
        await self.bot_dispatcher.dispatch(self.g_ctx, event)
        reply = event.reply.await_args.args[0]
        self.assertIn("Usage: !witharg", reply)


class HelpAcrossPrefixes(AsyncTestCase):
    """`!help` and `?help` produce identical output that lists both prefixes."""

    async def asyncSetUp(self) -> None:
        from bot.cogs.help import HelpCog

        self.g_ctx = GlobalContext()
        self.event_manager = EventManager(self.g_ctx)
        self.event_manager.add_dispatcher(CommandDispatcher(prefix="!", dispatcher_id=Dispatcher.Command))
        self.event_manager.add_dispatcher(
            CommandDispatcher(prefix="?", dispatcher_id=Dispatcher.HelperCommand)
        )

        class BotOnlyCog(Cog):
            @command(name="alpha")
            async def alpha(self, ctx: CommandEvent) -> None:
                pass

        class HelperOnlyCog(Cog):
            default_dispatchers = Prefixes.HELPER

            @command(name="beta")
            async def beta(self, ctx: CommandEvent) -> None:
                pass

        class BothCog(Cog):
            @command(name="gamma", prefixes=Prefixes.BOTH)
            async def gamma(self, ctx: CommandEvent) -> None:
                pass

        await self.event_manager.add_cog(HelpCog)
        await self.event_manager.add_cog(BotOnlyCog)
        await self.event_manager.add_cog(HelperOnlyCog)
        await self.event_manager.add_cog(BothCog)
        self.help_cog = self.event_manager.cogs["HelpCog"]

    def command_event(self, prefix: str) -> CommandEvent:
        message = make_message()
        message.text = f"{prefix}help"
        message.reply = mock.AsyncMock()
        return CommandEvent(
            message=message, prefix=prefix, invoked_with="help",
            parsed_args=None, parameters_text="",
        )

    async def upload(self, ctx: CommandEvent) -> str:
        uploaded: list[str] = []

        async def fake_upload(text: str, **kwargs) -> str:
            uploaded.append(text)
            return "https://borkedbin.example/abc123"

        with mock.patch("bot.cogs.help.upload_to_bin", side_effect=fake_upload):
            await self.help_cog.help(ctx)

        self.assertEqual(len(uploaded), 1)
        return uploaded[0]

    async def test_help_on_both_prefixes_is_identical(self) -> None:
        bot_paste = await self.upload(self.command_event("!"))
        helper_paste = await self.upload(self.command_event("?"))
        self.assertEqual(bot_paste, helper_paste)

    async def test_help_lists_commands_from_both_dispatchers(self) -> None:
        paste = await self.upload(self.command_event("!"))

        self.assertIn("`!alpha`", paste)
        self.assertIn("`?beta`", paste)
        self.assertIn("`!gamma/?gamma`", paste)

    async def test_help_with_name_finds_commands_on_either_prefix(self) -> None:
        for prefix, name in (("!", "beta"), ("?", "alpha")):
            ctx = self.command_event(prefix)
            await self.help_cog.help(ctx, command_name=name)
            reply = ctx.message.reply.await_args.args[0]
            self.assertIn(f"Usage: ", reply)
            self.assertIn(name, reply)

            ctx = self.command_event(prefix)
            await self.help_cog.help(ctx, command_name="gamma")
            reply = ctx.message.reply.await_args.args[0]
            self.assertIn("!gamma/?gamma", reply)

    async def test_help_lists_every_match_for_a_shared_name(self) -> None:
        class SharedCog(Cog):
            default_dispatchers = Prefixes.BOTH

            @command(name="omega")
            async def omega(self, ctx: CommandEvent) -> None:
                pass

        await self.event_manager.add_cog(SharedCog)
        ctx = self.command_event("!")
        await self.help_cog.help(ctx, command_name="omega")
        # The same listener, so it shows once with both prefixes.
        self.assertEqual(ctx.message.reply.await_count, 1)
        self.assertIn("!omega/?omega", ctx.message.reply.await_args.args[0])

    async def test_help_shows_both_implementations_of_a_shared_name(self) -> None:
        class ClashCog(Cog):
            @command(name="character")
            async def character(self, ctx: CommandEvent) -> None:
                """Bot-side character."""

            @command(name="character", prefixes=Prefixes.HELPER)
            async def helper_character(self, ctx: CommandEvent) -> None:
                """Helper-side character."""

        await self.event_manager.add_cog(ClashCog)
        ctx = self.command_event("?")
        await self.help_cog.help(ctx, command_name="character")

        replies = [call.args[0] for call in ctx.message.reply.await_args_list]
        self.assertEqual(len(replies), 2)
        self.assertIn("Usage: !character", replies[0])
        self.assertIn("Usage: ?character", replies[1])

    async def test_dispatch_of_helper_help_answers(self) -> None:
        ctx = self.command_event("?")
        ctx.message.text = "?help gamma"
        result = await self.event_manager.dispatchers[Dispatcher.HelperCommand].dispatch(
            self.g_ctx, ctx.message, respond_to_errors=False
        )
        self.assertIsNone(result.error)
        reply = ctx.message.reply.await_args.args[0]
        self.assertIn("!gamma/?gamma", reply)


class RawParameters(AsyncTestCase):
    async def invoke(self, func, text: str) -> None:
        event = make_command()
        event.parsed_args = CommandArgs(text)
        await CommandListener(func).invoke(None, event)

    async def test_raw_parameter_takes_text_verbatim(self) -> None:
        received = {}

        @parameter("question", raw=True)
        async def sample(g_ctx, ctx: CommandEvent, question: str | None = None) -> None:
            received["question"] = question

        await self.invoke(sample, ASK_COMPUTE)
        self.assertEqual(received["question"], ASK_COMPUTE)

    async def test_greedy_parameter_still_rejects_unknown_flags(self) -> None:
        @parameter("question", greedy=True)
        async def sample(g_ctx, ctx: CommandEvent, question: str | None = None) -> None:
            pass

        with self.assertRaises(UnknownFlagError):
            await self.invoke(sample, ASK_COMPUTE)

    async def test_flags_before_raw_parameter_still_bind(self) -> None:
        received = {}

        @parameter("text", raw=True)
        async def sample(g_ctx, ctx: CommandEvent, first: str, text: str, *, channel: str = "this") -> None:
            received.update(first=first, text=text, channel=channel)

        await self.invoke(sample, "channel=town1 one  two \"x\" c=d")
        self.assertEqual(received, {"first": "one", "text": "two \"x\" c=d", "channel": "town1"})

    async def test_raw_parameter_keeps_its_own_name_literally(self) -> None:
        received = {}

        @parameter("text", raw=True)
        async def sample(g_ctx, ctx: CommandEvent, text: str) -> None:
            received["text"] = text

        await self.invoke(sample, 'text="hello there"')
        self.assertEqual(received["text"], 'text="hello there"')


if __name__ == "__main__":
    unittest.main()
