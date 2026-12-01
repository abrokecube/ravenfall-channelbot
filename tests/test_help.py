"""Run with: python -m unittest tests.test_help"""

from __future__ import annotations

import unittest
from unittest import mock

from bot.cogs.help import HelpCog, MAX_CHAT_LENGTH
from bot.commands.checks import MinPermissionLevel
from bot.commands.cog import Cog
from bot.commands.cooldown import Cooldown
from bot.commands.decorators import checks, command, cooldown, parameter
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import BucketType, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import CommandEvent, MessageEvent
from bot.commands.global_context import GlobalContext


class SamplePublicCog(Cog):
    help_doc = """
    Overview:
      Sample feature documentation for public commands.
    """

    @command(name="alpha", aliases=["a"])
    @cooldown(1, 30, BucketType.USER)
    async def alpha(self, ctx: CommandEvent, target: str, *, verbose: bool = False):
        """Run the alpha action.

        Extra detail about alpha.

        Args:
            target: Target name to act on.
            verbose: Show extra output.
        """

    @command(name="secret", hidden=True)
    async def secret(self, ctx: CommandEvent):
        """Hidden command."""


class SampleAdminCog(Cog):
    @command(name="nuke")
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    @parameter("confirm", aliases=["y"])
    async def nuke(self, ctx: CommandEvent, *, confirm: bool = False):
        """Reset everything.

        Args:
            confirm: Confirm the reset.
        """


def make_command_event(
    roles: set[UserRole] | None = None,
    prefix: str = "!",
) -> tuple[CommandEvent, mock.AsyncMock]:
    msg = MessageEvent(
        data={},
        text=f"{prefix}help",
        id="msg-1",
        author_login="viewer",
        author_name="viewer",
        author_id="u1",
        author_roles=roles if roles is not None else {UserRole.USER},
        room_name="town1",
        room_id="r1",
        room_capabilities=None,
        bot_user_login="bot",
        bot_user_name="bot",
        bot_user_id="b1",
    )
    reply_mock = mock.AsyncMock()
    msg.reply = reply_mock  # type: ignore[method-assign]
    ctx = CommandEvent(
        message=msg,
        prefix=prefix,
        invoked_with="help",
        parsed_args=None,
        parameters_text="",
    )
    return ctx, reply_mock


class HelpCogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.g_ctx = GlobalContext()
        self.event_manager = EventManager(self.g_ctx)
        self.dispatcher = CommandDispatcher()
        self.event_manager.add_dispatcher(self.dispatcher)
        await self.event_manager.add_cog(HelpCog)
        await self.event_manager.add_cog(SamplePublicCog)
        await self.event_manager.add_cog(SampleAdminCog)
        self.help_cog: HelpCog = self.event_manager.cogs["HelpCog"]

    async def test_help_uploads_paste_with_list_then_details_by_category(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        uploaded: list[str] = []

        async def fake_upload(text: str) -> str:
            uploaded.append(text)
            return "https://pastes.dev/abc123"

        with mock.patch("bot.cogs.help.upload_to_bin", side_effect=fake_upload):
            await self.help_cog.help(ctx)

        reply.assert_awaited_once()
        reply_text = reply.await_args.args[0]
        self.assertIn("https://pastes.dev/abc123", reply_text)
        self.assertEqual(len(uploaded), 1)

        paste = uploaded[0]
        # Top command list appears before the separator and detailed sections
        list_idx = paste.index("SamplePublic:\n  alpha")
        sep_idx = paste.index("-" * 60)
        detail_idx = paste.index("=== SamplePublic ===")
        doc_idx = paste.index("Sample feature documentation for public commands.")
        cmd_idx = paste.index("!alpha <target: Text> (--verbose: Boolean)")
        self.assertLess(list_idx, sep_idx)
        self.assertLess(sep_idx, detail_idx)
        self.assertLess(detail_idx, doc_idx)
        self.assertLess(doc_idx, cmd_idx)

        # Detailed entry includes usage, descriptions, aliases, cooldown, and args
        self.assertIn("Run the alpha action.", paste)
        self.assertIn("Extra detail about alpha.", paste)
        self.assertIn("Aliases: a", paste)
        self.assertIn("Cooldown: 30s (user)", paste)
        self.assertIn("Target name to act on.", paste)
        self.assertIn("Show extra output.", paste)

        # Admin-only and hidden commands are excluded for regular user
        self.assertNotIn("nuke", paste)
        self.assertNotIn("secret", paste)

    async def test_help_all_includes_restricted_but_not_hidden(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        uploaded: list[str] = []

        async def fake_upload(text: str) -> str:
            uploaded.append(text)
            return "https://pastes.dev/all123"

        with mock.patch("bot.cogs.help.upload_to_bin", side_effect=fake_upload):
            await self.help_cog.help(ctx, all_=True)

        reply.assert_awaited_once()
        paste = uploaded[0]
        self.assertIn("SampleAdmin:\n  nuke", paste)
        self.assertIn("=== SampleAdmin ===", paste)
        self.assertIn("Limited to: Administrator", paste)
        self.assertIn("aliases: y", paste)
        self.assertNotIn("secret", paste)

    async def test_help_specific_command_and_arg_reply_directly(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        with mock.patch("bot.cogs.help.upload_to_bin") as upload_mock:
            await self.help_cog.help(ctx, command_name="alpha")
            await self.help_cog.help(ctx, command_name="alpha target")

        upload_mock.assert_not_called()
        self.assertEqual(reply.await_count, 2)
        self.assertIn("Usage: !alpha", reply.await_args_list[0].args[0])
        self.assertIn("Target name to act on.", reply.await_args_list[1].args[0])

    async def test_help_falls_back_to_single_line_when_upload_fails_and_fits(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        with mock.patch("bot.cogs.help.upload_to_bin", side_effect=RuntimeError("boom")):
            with self.assertLogs("bot.cogs.help", "ERROR"):
                await self.help_cog.help(ctx)

        reply.assert_awaited_once()
        reply_text = reply.await_args.args[0]
        self.assertTrue(reply_text.startswith("Commands: "))
        self.assertIn("alpha", reply_text)

    async def test_help_falls_back_to_error_message_when_upload_fails_and_too_long(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        long_list = "Commands: " + ("x" * MAX_CHAT_LENGTH)
        with (
            mock.patch("bot.cogs.help.upload_to_bin", return_value=None),
            mock.patch.object(self.help_cog, "build_command_list_single_line", return_value=long_list),
        ):
            await self.help_cog.help(ctx)

        reply.assert_awaited_once()
        self.assertIn("Couldn't upload the command list", reply.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
