"""Run with: python -m unittest tests.test_command_framework"""

import unittest
from unittest import mock

from bot.commands.checks import HasRole, TwitchOnly
from bot.commands.cooldown import Cooldown
from bot.commands.decorators import checks, parameter
from bot.commands.enums import BucketType, UserRole
from bot.commands.events import CommandEvent, MessageEvent, TwitchMessageEvent
from bot.commands.exceptions import ArgumentConversionError, UnknownFlagError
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
