"""Run with: python -m unittest tests.test_help"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bot.cogs.help import HelpCog, MAX_CHAT_LENGTH, SiteHelp
from bot.helppage import load_help, save_help
from bot.commands.checks import MinPermissionLevel
from bot.commands.cog import Cog
from bot.commands.cooldown import Cooldown
from bot.commands.decorators import checks, command, cooldown, parameter
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import BucketType, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import CommandEvent, MessageEvent
from bot.commands.global_context import GlobalContext
from utils import utils
from utils.utils import upload_to_borkedbin
from tests.async_case import AsyncTestCase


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
            target: Target name to act on, such as `bob`.
            verbose: Show **extra** output.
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


class HelpCogTests(AsyncTestCase):
    async def asyncSetUp(self) -> None:
        self.g_ctx = GlobalContext()
        self.event_manager = EventManager(self.g_ctx)
        self.dispatcher = CommandDispatcher()
        self.event_manager.add_dispatcher(self.dispatcher)
        await self.event_manager.add_cog(HelpCog)
        await self.event_manager.add_cog(SamplePublicCog)
        await self.event_manager.add_cog(SampleAdminCog)
        self.help_cog: HelpCog = self.event_manager.cogs["HelpCog"]
        # No site: the list goes to BorkedBin (SiteHelpTests covers the site).
        self.help_cog._site = None

    async def test_help_uploads_paste_with_list_then_details_by_category(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        uploaded: list[tuple[str, dict]] = []

        async def fake_upload(text: str, **kwargs) -> str:
            uploaded.append((text, kwargs))
            return "https://borkedbin.example/abc123"

        with mock.patch("bot.cogs.help.upload_to_bin", side_effect=fake_upload):
            await self.help_cog.help(ctx)

        reply.assert_awaited_once()
        reply_text = reply.await_args.args[0]
        self.assertIn("https://borkedbin.example/abc123", reply_text)
        self.assertIn("(Use !help <command>", reply_text)
        self.assertNotIn("`", reply_text)
        self.assertEqual(len(uploaded), 1)

        paste, upload_kwargs = uploaded[0]
        self.assertEqual(upload_kwargs, {"markdown": True, "title": "Bot Commands"})

        # Top command list appears before the separator and detailed sections
        list_idx = paste.index("- **SamplePublic:** `!alpha`")
        sep_idx = paste.index("\n---\n")
        detail_idx = paste.index("## SamplePublic")
        doc_idx = paste.index("Sample feature documentation for public commands.")
        cmd_idx = paste.index("### `!alpha <target: Text> (--verbose: Boolean)`")
        self.assertLess(list_idx, sep_idx)
        self.assertLess(sep_idx, detail_idx)
        self.assertLess(detail_idx, doc_idx)
        self.assertLess(doc_idx, cmd_idx)

        # Detailed entry includes usage, descriptions, aliases, cooldown, and args
        self.assertIn("Run the alpha action.", paste)
        self.assertIn("Extra detail about alpha.", paste)
        self.assertIn("- **Aliases:** `a`", paste)
        self.assertIn("- **Cooldown:** 30s (user)", paste)
        self.assertIn("Target name to act on, such as `bob`.", paste)
        self.assertIn("Show **extra** output.", paste)
        self.assertIn("Use `!help` <command> [arg] in chat", paste)

        # Admin-only and hidden commands are excluded for regular user
        self.assertNotIn("nuke", paste)
        self.assertNotIn("secret", paste)

    async def test_help_all_includes_restricted_but_not_hidden(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        uploaded: list[tuple[str, dict]] = []

        async def fake_upload(text: str, **kwargs) -> str:
            uploaded.append((text, kwargs))
            return "https://borkedbin.example/all123"

        with mock.patch("bot.cogs.help.upload_to_bin", side_effect=fake_upload):
            await self.help_cog.help(ctx, all_=True)

        reply.assert_awaited_once()
        paste, upload_kwargs = uploaded[0]
        self.assertEqual(upload_kwargs, {"markdown": True, "title": "Bot Commands (All)"})
        self.assertIn("- **SampleAdmin:** `!nuke`", paste)
        self.assertIn("## SampleAdmin", paste)
        self.assertIn("- **Limited to:** Administrator", paste)
        self.assertIn("aliases: `y`", paste)
        self.assertNotIn("secret", paste)

    async def test_help_specific_command_and_arg_reply_directly(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        with mock.patch("bot.cogs.help.upload_to_bin") as upload_mock:
            await self.help_cog.help(ctx, command_name="alpha")
            await self.help_cog.help(ctx, command_name="alpha target")

        upload_mock.assert_not_called()
        self.assertEqual(reply.await_count, 2)
        self.assertIn("Usage: !alpha", reply.await_args_list[0].args[0])
        self.assertIn("Target name to act on, such as bob.", reply.await_args_list[1].args[0])
        for call in reply.await_args_list:
            self.assertNotIn("`", call.args[0])
            self.assertNotIn("**", call.args[0])

    async def test_help_dispatch_parses_optional_union_argument(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        ctx.message.text = "!help alpha"

        result = await self.dispatcher.dispatch(self.g_ctx, ctx.message, respond_to_errors=False)

        self.assertIsNone(result.error)
        reply.assert_awaited_once()
        self.assertIn("Usage: !alpha", reply.await_args.args[0])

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

    async def test_help_omits_empty_string_defaults_and_uses_helper_category_names(self) -> None:
        from bot.cogs.helper.characters import HelperCharactersCog
        from bot.cogs.helper.smalltalk import SmallTalkCog
        from bot.commands.enums import Dispatcher

        helper_dispatcher = CommandDispatcher(prefix="?", dispatcher_id=Dispatcher.HelperCommand)
        self.event_manager.add_dispatcher(helper_dispatcher)
        await self.event_manager.add_cog(HelperCharactersCog)
        await self.event_manager.add_cog(SmallTalkCog)

        ctx, _ = make_command_event(roles={UserRole.USER}, prefix="?")
        paste = await self.help_cog.build_help_paste(ctx, show_more=False)
        assert paste is not None
        self.assertIn("## Characters (RavenNest)", paste)
        self.assertIn("## Small Talk", paste)
        self.assertNotIn("default: ``", paste)
        self.assertNotIn("rf_reauth", paste)

        all_paste = await self.help_cog.build_help_paste(ctx, show_more=True)
        assert all_paste is not None
        self.assertIn("`?rf_reauth`", all_paste)


class SiteHelpTests(AsyncTestCase):
    """`!help` with the public site set up: the list goes to `help.json` for `/help`."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "documents" / "help.json"
        self.event_manager = EventManager(GlobalContext())
        self.dispatcher = CommandDispatcher()
        self.event_manager.add_dispatcher(self.dispatcher)
        await self.event_manager.add_cog(HelpCog)
        await self.event_manager.add_cog(SamplePublicCog)
        await self.event_manager.add_cog(SampleAdminCog)
        self.help_cog: HelpCog = self.event_manager.cogs["HelpCog"]
        self.help_cog._site = SiteHelp("rf.example", self.path)

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_help_links_the_site_and_saves_every_command(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        with mock.patch("bot.cogs.help.upload_to_bin") as upload:
            await self.help_cog.help(ctx)
            await self.help_cog.help(ctx, all_=True)
        upload.assert_not_called()
        self.assertEqual(reply.await_args_list[0].args[0],
                         "Commands: rf.example/help (Use !help <command> for details on a specific command)")
        self.assertTrue(reply.await_args_list[1].args[0].startswith("Commands: rf.example/help/all ("))

        page = load_help(self.path)
        assert page is not None
        self.assertEqual(page.prefixes, ("!",))
        commands = {c.name: c for cat in page.categories for c in cat.commands}
        self.assertEqual(set(commands), {"help", "alpha", "nuke"})  # not the hidden one
        self.assertFalse(commands["alpha"].restricted)
        self.assertEqual(commands["alpha"].id, "alpha")
        self.assertEqual(commands["alpha"].aliases, ("a",))
        self.assertEqual(commands["alpha"].summary, "Run the alpha action.")
        self.assertIn("### `!alpha <target: Text> (--verbose: Boolean)`", commands["alpha"].markdown)
        self.assertTrue(commands["nuke"].restricted)
        self.assertEqual(commands["nuke"].limited_to, ("administrator",))
        public = {cat.name: cat for cat in page.categories}["SamplePublic"]
        self.assertIn("Sample feature documentation", public.guide)
        self.assertEqual(public.id, "cat-samplepublic")

    async def test_unchanged_list_is_not_rewritten(self) -> None:
        self.assertTrue(await self.help_cog.publish_site_help())
        first = self.path.stat().st_mtime_ns
        built = await self.help_cog.build_site_help()
        assert built is not None
        self.assertFalse(save_help(self.path, built[0]))
        self.assertTrue(await self.help_cog.publish_site_help())
        self.assertEqual(self.path.stat().st_mtime_ns, first)

    async def test_command_help_links_its_anchor(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        await self.help_cog.help(ctx, command_name="alpha")  # no list saved yet: no link
        self.assertNotIn("rf.example", reply.await_args.args[0])
        await self.help_cog.publish_site_help()
        await self.help_cog.help(ctx, command_name="alpha")
        await self.help_cog.help(ctx, command_name="nuke")
        await self.help_cog.help(ctx, command_name="alpha target")
        texts = [c.args[0] for c in reply.await_args_list[1:]]
        self.assertTrue(texts[0].startswith("Usage: !alpha"))
        self.assertTrue(texts[0].endswith(" · rf.example/help#alpha"))
        self.assertTrue(texts[1].endswith(" · rf.example/help/all#nuke"))
        self.assertNotIn("rf.example", texts[2])

    async def test_falls_back_to_the_paste_when_saving_fails(self) -> None:
        ctx, reply = make_command_event(roles={UserRole.USER})
        with (
            mock.patch("bot.cogs.help.save_help", side_effect=OSError("disk")),
            mock.patch("bot.cogs.help.upload_to_bin", return_value="https://bin.example/x") as upload,
            self.assertLogs("bot.cogs.help", "ERROR"),
        ):
            await self.help_cog.help(ctx)
        upload.assert_awaited_once()
        self.assertIn("https://bin.example/x", reply.await_args.args[0])


class BorkedBinUploadTests(AsyncTestCase):
    async def test_upload_to_borkedbin_markdown_uses_markdown_endpoint_and_title(self) -> None:
        response = mock.AsyncMock()
        response.status = 200
        response.json.return_value = {"id": "abc", "url": "https://bin.example/abc"}

        session = mock.AsyncMock()
        session.post.return_value = response
        session_cm = mock.AsyncMock()
        session_cm.__aenter__.return_value = session
        session_cm.__aexit__.return_value = False

        settings = mock.Mock(borkedbin_host="https://bin.example", borkedbin_api_key="secret-key")
        with (
            mock.patch("utils.utils.get_settings", return_value=settings),
            mock.patch("utils.utils.aiohttp.ClientSession", return_value=session_cm),
        ):
            url = await upload_to_borkedbin("# Hello", markdown=True, title="Bot Commands")

        self.assertEqual(url, "https://bin.example/abc")
        session.post.assert_awaited_once_with(
            "https://bin.example/api/add/markdown",
            headers={"X-Api-Key": "secret-key"},
            json={"content": "# Hello", "title": "Bot Commands"},
        )

    async def test_upload_to_borkedbin_text_sends_wrap(self) -> None:
        response = mock.AsyncMock()
        response.status = 200
        response.json.return_value = {"id": "abc", "url": "https://bin.example/abc"}
        session = mock.AsyncMock()
        session.post.return_value = response
        session_cm = mock.AsyncMock()
        session_cm.__aenter__.return_value = session
        session_cm.__aexit__.return_value = False

        settings = mock.Mock(borkedbin_host="https://bin.example", borkedbin_api_key="secret-key")
        with (
            mock.patch("utils.utils.get_settings", return_value=settings),
            mock.patch("utils.utils.aiohttp.ClientSession", return_value=session_cm),
        ):
            await upload_to_borkedbin("table", wrap="off")
            await upload_to_borkedbin("# md", markdown=True, wrap="off")

        self.assertEqual(session.post.await_args_list[0].kwargs["json"], {"content": "table", "wrap": "off"})
        # The markdown endpoint has no wrap setting.
        self.assertEqual(session.post.await_args_list[1].kwargs["json"], {"content": "# md"})


def _response(status: int = 200, json_body=None, cookies=None):
    response = mock.MagicMock()
    response.status = status
    response.json = mock.AsyncMock(return_value=json_body)
    response.read = mock.AsyncMock(return_value=b"")
    response.cookies = cookies or {}
    cm = mock.MagicMock()
    cm.__aenter__ = mock.AsyncMock(return_value=response)
    cm.__aexit__ = mock.AsyncMock(return_value=False)
    return cm


class RentryUploadTests(AsyncTestCase):
    def _session(self, post_body=None, token="tok123"):
        cookie = mock.Mock(value=token)
        session = mock.MagicMock()
        session.get.return_value = _response(cookies={"csrftoken": cookie} if token else {})
        session.post.return_value = _response(
            json_body=post_body or {"status": "200", "content": "OK", "url": "https://rentry.co/abc"}
        )
        return session

    async def test_rentry_posts_text_with_the_csrf_token(self) -> None:
        session = self._session()
        with mock.patch("utils.utils.get_session", return_value=session):
            url = await utils.upload_to_rentry("a\nb", markdown=False)

        self.assertEqual(url, "https://rentry.co/abc")
        kwargs = session.post.call_args.kwargs
        self.assertEqual(kwargs["data"]["csrfmiddlewaretoken"], "tok123")
        self.assertEqual(kwargs["data"]["text"], "```\na\nb\n```")
        self.assertEqual(kwargs["headers"]["Cookie"], "csrftoken=tok123")

    async def test_rentry_markdown_gets_title_heading(self) -> None:
        session = self._session()
        with mock.patch("utils.utils.get_session", return_value=session):
            await utils.upload_to_rentry("body", markdown=True, title="Bot Commands")
            await utils.upload_to_rentry("# Own heading", markdown=True, title="Bot Commands")

        texts = [c.kwargs["data"]["text"] for c in session.post.call_args_list]
        self.assertEqual(texts, ["# Bot Commands\n\nbody", "# Own heading"])

    async def test_rentry_refusal_returns_none(self) -> None:
        session = self._session(post_body={"status": "400", "content": "bad"})
        with mock.patch("utils.utils.get_session", return_value=session):
            self.assertIsNone(await utils.upload_to_rentry("x"))

    async def test_upload_to_bin_falls_back_to_rentry(self) -> None:
        settings = mock.Mock(pastebin_provider="borkedbin")
        for primary in (mock.AsyncMock(return_value=None), mock.AsyncMock(side_effect=RuntimeError("down"))):
            rentry = mock.AsyncMock(return_value="https://rentry.co/abc")
            with (
                mock.patch("utils.utils.get_settings", return_value=settings),
                mock.patch("utils.utils.upload_to_borkedbin", primary),
                mock.patch("utils.utils.upload_to_rentry", rentry),
            ):
                url = await utils.upload_to_bin("# Hi", markdown=True, title="T")
            self.assertEqual(url, "https://rentry.co/abc")
            rentry.assert_awaited_once_with("# Hi", markdown=True, title="T")

    async def test_upload_to_bin_skips_rentry_when_primary_works(self) -> None:
        settings = mock.Mock(pastebin_provider="pastes")
        rentry = mock.AsyncMock()
        with (
            mock.patch("utils.utils.get_settings", return_value=settings),
            mock.patch("utils.utils.upload_to_pastes", mock.AsyncMock(return_value="https://pastes.dev/x")),
            mock.patch("utils.utils.upload_to_rentry", rentry),
        ):
            self.assertEqual(await utils.upload_to_bin("x"), "https://pastes.dev/x")
        rentry.assert_not_awaited()

    async def test_upload_to_bin_falls_back_to_pastes_after_rentry(self) -> None:
        for provider in ("borkedbin", "rentry"):
            pastes = mock.AsyncMock(return_value="https://pastes.dev/x")
            with (
                mock.patch("utils.utils.get_settings", return_value=mock.Mock(pastebin_provider=provider)),
                mock.patch("utils.utils.upload_to_borkedbin", mock.AsyncMock(return_value=None)),
                mock.patch("utils.utils.upload_to_rentry", mock.AsyncMock(side_effect=RuntimeError("down"))),
                mock.patch("utils.utils.upload_to_pastes", pastes),
            ):
                url = await utils.upload_to_bin("# Hi", markdown=True, title="T")
            self.assertEqual(url, "https://pastes.dev/x")
            pastes.assert_awaited_once_with("# Hi")

    async def test_upload_to_bin_tries_pastes_once(self) -> None:
        pastes = mock.AsyncMock(return_value=None)
        with (
            mock.patch("utils.utils.get_settings", return_value=mock.Mock(pastebin_provider="pastes")),
            mock.patch("utils.utils.upload_to_rentry", mock.AsyncMock(return_value=None)),
            mock.patch("utils.utils.upload_to_pastes", pastes),
        ):
            self.assertIsNone(await utils.upload_to_bin("x"))
        pastes.assert_awaited_once()

    async def test_upload_to_bin_returns_none_when_both_fail(self) -> None:
        settings = mock.Mock(pastebin_provider="pastes")
        with (
            mock.patch("utils.utils.get_settings", return_value=settings),
            mock.patch("utils.utils.upload_to_pastes", mock.AsyncMock(return_value=None)),
            mock.patch("utils.utils.upload_to_rentry", mock.AsyncMock(side_effect=RuntimeError("down"))),
        ):
            self.assertIsNone(await utils.upload_to_bin("x"))


if __name__ == "__main__":
    unittest.main()
