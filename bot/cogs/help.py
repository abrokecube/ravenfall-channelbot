from __future__ import annotations

from collections import defaultdict
import inspect
import logging

from ..commands.cog import Cog
from ..commands.decorators import command, parameter
from ..commands.dispatchers import CommandDispatcher
from ..commands.enums import Dispatcher, ParameterKind
from ..commands.events import CommandEvent
from ..commands.exceptions import CheckFailure
from ..commands.listeners import CommandListener
from ..commands.modals import Parameter
from utils.utils import upload_to_bin

LOGGER = logging.getLogger(__name__)

MAX_CHAT_LENGTH = 500

COG_CATEGORY_NAMES: dict[str | None, str] = {
    "HelpCog": "Help",
    "InfoCog": "Info",
    "RedeemRFCog": "Credits, Stock & Scrolls",
    "ExchangeCog": "Item Exchange",
    "ControlCog": "Character Control",
    "AiHelpCog": "AI Help",
    "MusicCog": "Music",
    "GameCog": "Game & Towns",
    "BotStuffCog": "Bot & Processes",
    "RedeemCog": "Channel Points",
    "TestingCog": "Testing",
    "DebugCog": "Debug",
    "ExampleCog": "Example",
    None: "Other",
}


def category_display_name(cog_name: str | None) -> str:
    """Return a readable category label for a cog class name."""
    if cog_name in COG_CATEGORY_NAMES:
        return COG_CATEGORY_NAMES[cog_name]
    if cog_name is None:
        return "Other"
    stripped = cog_name.removesuffix("Cog")
    return stripped or cog_name


# Aliases for the old private names, kept so existing imports keep working.
_category_display_name = category_display_name


def _format_parameter_line(param: Parameter) -> str:
    """Format a single parameter bullet item in Markdown for the help paste."""
    display = param.get_parameter_display()
    help_text = param.help
    if not help_text:
        if param.kind == ParameterKind.VAR_KEYWORD:
            help_text = "Accepts any named argument."
        elif param.kind == ParameterKind.VAR_POSITIONAL:
            help_text = "Accepts any additional arguments."
        else:
            help_text = param.type_short_help or param.type_help or ""

    extras: list[str] = []
    if param.default != inspect.Parameter.empty and param.default is not False and param.default is not None:
        extras.append(f"default: `{param.default}`")
    if param.aliases:
        aliases_md = ", ".join(f"`{alias}`" for alias in sorted(param.aliases))
        extras.append(f"aliases: {aliases_md}")

    suffix = f" *({'; '.join(extras)})*" if extras else ""
    if help_text:
        return f"- `{display}` — {help_text}{suffix}"
    return f"- `{display}`{suffix}"


def format_command_block(prefix: str, cmd: CommandListener) -> str:
    """Format a single command's full help entry in Markdown for the help paste."""
    blocks: list[str] = [f"### `{cmd.get_usage_text(prefix)}`"]

    short_desc = (cmd.short_help or "").strip()
    long_desc = (cmd.help or "").strip()
    if short_desc:
        blocks.append(short_desc)
    if long_desc and long_desc != short_desc:
        # Join wrapped docstring lines into a clean Markdown paragraph
        paragraph = " ".join(line.strip() for line in long_desc.splitlines() if line.strip())
        if paragraph:
            blocks.append(paragraph)

    meta_lines: list[str] = []
    if cmd.aliases:
        aliases_md = ", ".join(f"`{alias}`" for alias in sorted(cmd.aliases))
        meta_lines.append(f"- **Aliases:** {aliases_md}")

    if cmd.checks:
        restr_to = [
            check.title or check.short_help or check.help or check.__class__.__name__
            for check in cmd.checks
        ]
        meta_lines.append(f"- **Limited to:** {', '.join(restr_to).capitalize()}")

    if cmd.cooldown:
        cd_buckets = ", ".join(b.name.lower() for b in cmd.cooldown.bucket)
        if cmd.cooldown.rate == 1:
            meta_lines.append(f"- **Cooldown:** {cmd.cooldown.per}s ({cd_buckets})")
        else:
            meta_lines.append(f"- **Cooldown:** {cmd.cooldown.rate}x/{cmd.cooldown.per}s ({cd_buckets})")

    if meta_lines:
        blocks.append("\n".join(meta_lines))

    visible_params = [p for p in cmd.parameters if not p.hidden]
    if visible_params:
        param_lines = [_format_parameter_line(param) for param in visible_params]
        blocks.append("**Args:**\n\n" + "\n".join(param_lines))

    return "\n\n".join(blocks)


# Alias for the old private name, kept so existing imports keep working.
_format_command_block = format_command_block


class HelpCog(Cog):
    """Provides the !help command and formats command documentation."""

    help_doc = """
    **How to read command syntax:**

    | Syntax | Meaning |
    | --- | --- |
    | `<arg>` | Required positional argument |
    | `(arg)` | Optional positional argument |
    | `(--flag)` | Optional named flag (cannot be passed positionally) |
    | `arg: Type` | Expected input type (e.g. `Text`, `Number`, `Boolean`, `Item`, `RFChannel`) |

    **How arguments work:**

    - **Positional arguments** are separated by spaces in the order shown (e.g. `!credits buy "rune sword" 5`).
    - **Multi-word values:** Wrap values with spaces in `"double quotes"` or `'single quotes'` (escape inner quotes with `\\"` or `\\'`). Some trailing text or item arguments automatically accept multiple words without quotes.
    - **Flags & named arguments** can be placed anywhere after the command name, and even positional arguments can be passed by name:
        - **Value flags must use `=` or `:` with no spaces** — e.g. `--channel=town1`, `--channel:town1`, `-c=town1`, or `-c:town1` (writing `--channel town1` with a space will not attach the value).
        - For parameter names of 3 or more letters, leading dashes are optional: `channel=town1` or `channel:town1`. Single-letter aliases need a leading `-` (e.g. `-c=town1`).
        - Quote multi-word flag values after `=` or `:`: `--reason="scheduled update"`.
        - **Boolean flags** act as switches: `-a` or `--all` sets the flag to `true`. You can also pass an explicit value like `--all=false` (`true`, `yes`, `1`, `on` are true; anything else is false).

    **Examples:**

    ```text
    !help -a
    !help queuescroll scroll_type
    !stock "rune sword" -c=town1
    !credits buy item="rune sword" count=5 --channel:town1
    !playerlist --sort=level -r
    ```

    **Tips:**

    - Run `!help <command>` in chat for a quick one-line summary.
    - Run `!help <command> <arg>` for details on a specific argument.
    - Run `!help -a` (or `!help --all`) to include commands restricted to mods/admins.
    - Most town-scoped commands accept `-c=<town>` / `--channel=<town>` and default to the current channel.
    """

    async def _get_visible_commands_by_category(
        self,
        ctx: CommandEvent | None = None,
        show_more: bool = False,
    ) -> list[tuple[str, Cog | None, list[CommandListener]]]:
        """Collect visible commands grouped by cog category.

        Args:
            ctx: The invoking command event used to evaluate permission checks.
            show_more: When True, include commands hidden by permission checks.

        Returns:
            List of (category_name, cog, sorted_commands) tuples for non-empty categories.
        """
        cogs_dict: dict[str | None, list[CommandListener]] = defaultdict(list)
        cog_instances: dict[str | None, Cog | None] = {}
        cmd_dispatcher: CommandDispatcher | None = self.event_manager.dispatchers.get(Dispatcher.Command)

        if cmd_dispatcher is not None:
            for lis in cmd_dispatcher.listeners.values():
                cog_name = lis.cog.__class__.__name__ if lis.cog else None
                cogs_dict[cog_name].append(lis)
                if cog_name not in cog_instances:
                    cog_instances[cog_name] = lis.cog

        categories: list[tuple[str, Cog | None, list[CommandListener]]] = []
        for cog_name, commands in cogs_dict.items():
            visible_cmds: list[CommandListener] = []
            for c in commands:
                if c.hidden:
                    continue

                should_hide = False
                if ctx and not show_more:
                    for check in c.checks:
                        if check.hide_in_help:
                            try:
                                check_result = check.check(self.global_context, ctx)
                                if inspect.isawaitable(check_result):
                                    check_result = await check_result

                                if isinstance(check_result, str) or not check_result:
                                    should_hide = True
                                    break
                            except CheckFailure:
                                should_hide = True
                                break
                            except Exception as e:
                                LOGGER.warning(f"Check failed to execute: {e}", exc_info=True)

                if not should_hide:
                    visible_cmds.append(c)

            if visible_cmds:
                visible_cmds.sort(key=lambda cmd: cmd.name)
                categories.append((category_display_name(cog_name), cog_instances.get(cog_name), visible_cmds))

        return categories

    async def build_command_list_single_line(
        self,
        ctx: CommandEvent | None = None,
        show_more: bool = False,
    ) -> str:
        """Build a compact single-line command list grouped by category.

        Args:
            ctx: The invoking command event used to filter by permissions.
            show_more: When True, include commands hidden by permission checks.

        Returns:
            A single-line string listing visible command names by category.
        """
        categories = await self._get_visible_commands_by_category(ctx, show_more=show_more)
        commands_lists = [", ".join(c.name for c in cmds) for _, _, cmds in categories]
        return f"Commands: {' | '.join(commands_lists)}"

    async def build_help_paste(
        self,
        ctx: CommandEvent | None = None,
        show_more: bool = False,
    ) -> str | None:
        """Build the full Markdown help document for paste upload.

        The document starts with a categorized command list, followed by
        feature documentation (where provided by a cog) and detailed help
        entries for every command in each category.

        Args:
            ctx: The invoking command event used to filter by permissions and get the prefix.
            show_more: When True, include commands hidden by permission checks.

        Returns:
            Formatted Markdown help document, or None if no commands are visible.
        """
        categories = await self._get_visible_commands_by_category(ctx, show_more=show_more)
        if not categories:
            return None

        prefix = ctx.prefix if ctx else "!"
        sections: list[str] = [
            "# Commands",
            f"Use `{prefix}help <command> [arg]` in chat for details on a specific command.",
        ]

        # Top section: categorized command list
        list_lines: list[str] = []
        for category_name, _, cmds in categories:
            cmd_list = ", ".join(f"`{c.name}`" for c in cmds)
            list_lines.append(f"- **{category_name}:** {cmd_list}")
        sections.append("\n".join(list_lines))
        sections.append("---")

        # Bottom section: feature docs + detailed help for every command, split by category
        for category_name, cog, cmds in categories:
            sections.append(f"## {category_name}")
            if cog and cog.help_doc:
                cleaned_doc = inspect.cleandoc(cog.help_doc)
                if cleaned_doc:
                    sections.append(cleaned_doc)
            for cmd in cmds:
                sections.append(format_command_block(prefix, cmd))

        return "\n\n".join(sections).rstrip() + "\n"

    def build_command_info_single_line(
        self,
        ctx: CommandEvent,
        command: CommandListener,
        invoked_name: str,
    ) -> str:
        """Build a single-line usage and help summary for one command."""
        return f"Usage: {command.get_help_text(ctx.prefix, invoked_name)}"

    def build_arg_info_single_line(
        self,
        ctx: CommandEvent,
        command: CommandListener,
        arg_name: str,
    ) -> str:
        """Build a single-line help summary for one command argument."""
        matched_arg_name = command.arg_mappings.get(arg_name, None)
        if not matched_arg_name:
            return f"Argument '{arg_name}' not found in command '{command.name}'."
        param_data = command.parameters_map.get(matched_arg_name)
        if not param_data:
            return f"Argument '{arg_name}' not found in command '{command.name}'."
        return param_data.get_help_text(arg_name)

    @command(name="help")
    @parameter("command_name", greedy=True)
    @parameter("all_", display_name="all", aliases=["a", "more", "m"])
    @parameter("kwargs", hidden=True)
    async def help(
        self,
        ctx: CommandEvent,
        command_name: str | None = None,
        all_: bool = False,
        **kwargs,
    ) -> None:
        """Show help for a command or link to the full command list.

        Args:
            command_name: Command name (and optional argument name) to look up.
            all_: Include commands you don't have permission to use.
        """
        cmd_dispatcher: CommandDispatcher | None = self.event_manager.dispatchers.get(Dispatcher.Command)
        if not cmd_dispatcher:
            return

        if kwargs and command_name:
            command_name += " " + " ".join(kwargs.keys())

        if command_name:
            cmd_name, param_name = cmd_dispatcher._find_command(command_name)
            if cmd_name is None:
                await ctx.message.reply(f"Command '{command_name}' not found.")
                return
            cmd_listener = cmd_dispatcher.listeners_and_aliases[cmd_name]
            if not param_name:
                await ctx.message.reply(self.build_command_info_single_line(ctx, cmd_listener, command_name))
            else:
                await ctx.message.reply(self.build_arg_info_single_line(ctx, cmd_listener, param_name))
            return

        paste_text = await self.build_help_paste(ctx, show_more=all_)
        if not paste_text:
            await ctx.message.reply("No commands available.")
            return

        paste_title = "Bot Commands (All)" if all_ else "Bot Commands"
        try:
            paste_url = await upload_to_bin(paste_text, markdown=True, title=paste_title)
        except Exception:
            LOGGER.exception("Failed to upload !help paste")
            paste_url = None

        if paste_url:
            await ctx.message.reply(
                f"Commands: {paste_url} (Use {ctx.prefix}help <command> for details on a specific command)"
            )
            return

        fallback = await self.build_command_list_single_line(ctx, show_more=all_)
        if len(fallback) <= MAX_CHAT_LENGTH:
            await ctx.message.reply(fallback)
        else:
            await ctx.message.reply(
                f"Couldn't upload the command list right now. Use {ctx.prefix}help <command> for a specific command."
            )
