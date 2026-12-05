"""Live bot helptext for the AI help tools: the bot's own commands, straight from the dispatcher.

`BotHelpStore` is a thin read-only view over the command dispatcher registered in
`EventManager`. It re-introspects the dispatcher's current listeners on every
call, so cogs registered after the store was built (and dynamically reloaded
cogs) are always reflected — no snapshot to go stale. Every method is
synchronous and safe to call from any thread or event loop: they only copy the
dispatcher's listener list and read in-memory command metadata, never chat state
or files. Matching `!help -a`, every non-hidden command is included, and the
formatted blocks keep each command's `Limited to:` permission checks so both
viewers and moderators get accurate answers.
"""

from __future__ import annotations

import inspect
import re
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from bot.ai_help.client import ToolError
from bot.cogs.help import (
    category_display_name,
    command_usage_text,
    format_command_block,
)

if TYPE_CHECKING:
    from bot.commands.cog import Cog
    from bot.commands.dispatchers import CommandDispatcher
    from bot.commands.event_manager import EventManager
    from bot.commands.listeners import CommandListener

MAX_COMMANDS_PER_READ = 5
MAX_CATEGORY_READ_CHARS = 16_000
SNIPPET_CHARS = 240
NO_COMMANDS_TEXT = "_No bot commands registered._"
_WORD_RE = re.compile(r"[a-z0-9]+")


def _clean_guide(cog: Cog | None) -> str | None:
    """A cog's cleaned `help_doc`, or None when it has no usable guide."""
    if cog is None or not cog.help_doc:
        return None
    cleaned = inspect.cleandoc(str(cog.help_doc)).strip()
    return cleaned or None


def _limited_to(cmd: CommandListener) -> str | None:
    """The command's `Limited to:` permission summary, as shown by `!help`."""
    if not cmd.checks:
        return None
    titles = [check.title or check.short_help or check.help or check.__class__.__name__ for check in cmd.checks]
    return ", ".join(titles).capitalize()


def _snippet(text: str, words: list[str], max_chars: int = SNIPPET_CHARS) -> str:
    """A flat one-line snippet of `text`, centred on the first matching word."""
    flat = re.sub(r"\s+", " ", text).strip()
    if len(flat) <= max_chars:
        return flat
    lower = flat.lower()
    pos = -1
    for word in words:
        idx = lower.find(word)
        if idx != -1 and (pos == -1 or idx < pos):
            pos = idx
    if pos == -1:
        return flat[: max_chars - 1].rstrip() + "…"
    start = max(0, pos - max_chars // 3)
    end = start + max_chars
    if end >= len(flat):
        end = len(flat)
        start = max(0, end - max_chars)
    out = flat[start:end].strip()
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(flat) else ""
    return f"{prefix}{out}{suffix}"


class BotHelpStore:
    """Read-only live helptext for the bot's own commands, for the AI help tools.

    Backed directly by the `EventManager`'s command dispatcher, it introspects the
    currently registered listeners on every call, so cogs registered after the
    store was built (and dynamically reloaded ones) are always reflected. All
    methods are synchronous and safe from any thread or event loop.

    Args:
        event_manager: The bot's event manager; its command dispatchers are read,
            both `!` and `?`.
        prefix: The fallback command prefix used in usage strings when a command
            wasn't registered through a dispatcher.
    """

    def __init__(self, event_manager: EventManager, prefix: str = "!"):
        self.event_manager = event_manager
        self.prefix = prefix

    # Snapshotting

    def _command_dispatchers(self) -> list[CommandDispatcher]:
        """The registered command dispatchers, `!` first, then `?`."""
        return self.event_manager.command_dispatchers()

    def _all_listeners(self) -> list[CommandListener]:
        """Every command listener, once, across all command dispatchers."""
        listeners: list[CommandListener] = []
        seen: set[int] = set()
        for cmd_dispatcher in self._command_dispatchers():
            for cmd in list(cmd_dispatcher.listeners.values()):
                if id(cmd) in seen:
                    continue
                seen.add(id(cmd))
                listeners.append(cmd)
        return listeners

    def _command_categories(self) -> list[tuple[str, Cog | None, list[CommandListener]]]:
        """Snapshot of the visible commands grouped by category, ready to render.

        Returns:
            `(category_display_name, cog, sorted_commands)` tuples per cog with at
            least one visible command, sorted by category name.
        """
        grouped: dict[str | None, list[CommandListener]] = defaultdict(list)
        cog_instances: dict[str | None, Cog | None] = {}
        for cmd in self._all_listeners():
            if cmd.hidden:
                continue
            cog_name = cmd.cog.__class__.__name__ if cmd.cog else None
            grouped[cog_name].append(cmd)
            if cog_name not in cog_instances:
                cog_instances[cog_name] = cmd.cog
        categories: list[tuple[str, Cog | None, list[CommandListener]]] = []
        for cog_name, commands in grouped.items():
            commands.sort(key=lambda cmd: cmd.name)
            categories.append((category_display_name(cog_name), cog_instances.get(cog_name), commands))
        categories.sort(key=lambda item: item[0].lower())
        return categories

    def _command_prefixes(self) -> list[str]:
        """The chat prefixes of the command dispatchers, for fallback usage strings."""
        return self.event_manager.command_prefixes() or [self.prefix]

    def _normalize_name(self, raw: str) -> str:
        """Lowercases and strips whitespace and any command prefix from a name."""
        name = " ".join(str(raw or "").split()).strip()
        prefixes = sorted(
            {self.prefix, *self._command_prefixes()}, key=len, reverse=True
        )
        changed = True
        while changed:
            changed = False
            for prefix in prefixes:
                if prefix and name.startswith(prefix):
                    name = name[len(prefix):].lstrip()
                    changed = True
                    break
        return name.lower()

    def _command_summary(self, cmd: CommandListener) -> dict[str, Any]:
        """The compact per-command summary used for category listings."""
        fallback = self._command_prefixes()
        return {
            "name": cmd.name,
            "aliases": sorted(cmd.aliases),
            "usage": command_usage_text(cmd, fallback),
            "short_help": (cmd.short_help or "").strip(),
            "limited_to": _limited_to(cmd),
        }

    # Index

    def index_text(self) -> str:
        """A compact categorized index of every visible bot command.

        Returns:
            One line per category — `- **Category** [has guide]: `cmd1`, `cmd2`, ...`
            — with `[has guide]` marking categories whose cog defines a usable
            `help_doc`, or `_No bot commands registered._` when nothing is visible.
        """
        categories = self._command_categories()
        if not categories:
            return NO_COMMANDS_TEXT
        lines: list[str] = []
        for cat_name, cog, commands in categories:
            marker = " [has guide]" if _clean_guide(cog) else ""
            names = ", ".join(f"`{cmd.name}`" for cmd in commands)
            lines.append(f"- **{cat_name}**{marker}: {names}")
        return "\n".join(lines)

    # Read

    def read(
        self,
        commands: list[str] | None = None,
        category: str | None = None,
        include_commands: bool = False,
    ) -> dict[str, Any]:
        """Read bot command helptext: 1-5 exact commands, or one category's guide.

        Args:
            commands: 1-5 exact command names or aliases (the leading command
                prefix is optional; case and extra whitespace are ignored).
            category: A category display name, matched case-insensitively (exact
                first, then a unique substring or cog-name match).
            include_commands: With `category`, return full Markdown helptext
                blocks instead of compact command summaries.

        Returns:
            With `commands`: `{"commands": {name: {category, name, help} or
            {error}}}`. With `category`: `{"category", "guide", "commands":
            [summaries or blocks], "truncated"?}` (plus `category_commands`
            instead of `commands` when both arguments are given, so the command
            lookups keep the `commands` key).

        Raises:
            ToolError: When neither argument is given, when more than
                `MAX_COMMANDS_PER_READ` commands are requested, or when the
                category matches nothing or more than one category.
        """
        if commands is None and category is None:
            raise ToolError("Pass either 'commands' (1-5 command names or aliases) or 'category'.")
        if commands is not None and category is not None:
            payload = self._read_category(category, include_commands=include_commands, command_list_key="category_commands")
            payload["commands"] = self._read_commands(commands)
            return payload
        if commands is not None:
            return {"commands": self._read_commands(commands)}
        return self._read_category(category, include_commands=include_commands)

    def _read_commands(self, commands: list[str]) -> dict[str, dict[str, Any]]:
        """Look up each requested command name or alias; misses become errors."""
        if not commands:
            raise ToolError("Pass 1-5 command names or aliases in 'commands'.")
        if len(commands) > MAX_COMMANDS_PER_READ:
            raise ToolError(f"Pass at most {MAX_COMMANDS_PER_READ} command names at once.")
        lookups: dict[str, dict[str, Any]] = {}
        for raw in commands:
            name = self._normalize_name(raw)
            cmd = None
            if name:
                for dispatcher in self._command_dispatchers():
                    found = dispatcher.listeners_and_aliases.get(name)
                    if found is not None and not found.hidden:
                        cmd = found
                        break
            if cmd is None or cmd.hidden:
                lookups[name or str(raw)] = {"error": "No such command"}
                continue
            cog_name = cmd.cog.__class__.__name__ if cmd.cog else None
            lookups[name] = {
                "category": category_display_name(cog_name),
                "name": cmd.name,
                "help": format_command_block(self._command_prefixes(), cmd),
            }
        return lookups

    def _resolve_category(self, query: str) -> tuple[str, Cog | None, list[CommandListener]]:
        """Match one category by display name: exact, then substring or cog name.

        Args:
            query: The category to find, case-insensitive.

        Returns:
            The matching `(category_name, cog, commands)` tuple.

        Raises:
            ToolError: When no category matches, or more than one does.
        """
        wanted = " ".join(str(query or "").split()).strip().lower()
        categories = self._command_categories()
        if not wanted:
            raise ToolError("Pass a category name in 'category'.")
        if not categories:
            raise ToolError("No bot commands are registered, so there are no categories yet.")
        for cat_name, cog, commands in categories:
            if cat_name.lower() == wanted:
                return cat_name, cog, commands
        matches = [
            (cat_name, cog, commands)
            for cat_name, cog, commands in categories
            if wanted in cat_name.lower() or (cog is not None and wanted in cog.__class__.__name__.lower())
        ]
        available = ", ".join(cat_name for cat_name, _, _ in categories)
        if not matches:
            raise ToolError(f"No such command category. Available: {available}")
        if len(matches) > 1:
            ambiguous = ", ".join(cat_name for cat_name, _, _ in matches)
            raise ToolError(f"Ambiguous category {query!r}; matches: {ambiguous}. Available: {available}")
        return matches[0]

    def _read_category(
        self,
        category: str,
        *,
        include_commands: bool,
        command_list_key: str = "commands",
    ) -> dict[str, Any]:
        """One category's guide plus its commands as summaries or full blocks."""
        cat_name, cog, commands = self._resolve_category(category)
        out: dict[str, Any] = {
            "category": cat_name,
            "guide": _clean_guide(cog),
        }
        if not include_commands:
            out[command_list_key] = [self._command_summary(cmd) for cmd in commands]
            return out
        blocks: list[str] = []
        used = 0
        truncated = False
        for cmd in commands:
            block = format_command_block(self._command_prefixes(), cmd)
            extra = len(block) + (2 if blocks else 0)
            if used + extra > MAX_CATEGORY_READ_CHARS:
                truncated = True
                break
            blocks.append(block)
            used += extra
        out[command_list_key] = blocks
        if truncated:
            out["truncated"] = True
        return out

    # Search

    def search(self, query: str, limit: int = 8) -> dict[str, Any]:
        """Keyword search over bot commands and category guides.

        Args:
            query: Free-text keywords: command names, aliases, argument names, or
                words from a description, argument help, or feature guide.
            limit: Maximum commands to return (clamped to 1..20).

        Returns:
            `{"commands": [{name, category, usage, short_help, limited_to,
            score}], "categories": [{category, has_guide, snippet, score}]}`,
            best matches first. A query that exactly names a command or alias
            ranks that command first.
        """
        cap = max(1, min(int(limit), 20))
        text = str(query or "")
        words = [w for w in _WORD_RE.findall(text.lower()) if len(w) >= 2]
        exact = self._normalize_name(text)
        categories = self._command_categories()

        command_hits: list[tuple[float, CommandListener, str]] = []
        for cat_name, _cog, commands in categories:
            for cmd in commands:
                score = self._score_command(cmd, words, exact)
                if score > 0:
                    command_hits.append((score, cmd, cat_name))
        command_hits.sort(key=lambda item: (-item[0], item[1].name))
        out_commands: list[dict[str, Any]] = []
        for score, cmd, cat_name in command_hits[:cap]:
            summary = self._command_summary(cmd)
            summary["category"] = cat_name
            summary["score"] = round(score, 2)
            out_commands.append(summary)

        category_hits: list[tuple[float, str, str]] = []
        for cat_name, cog, _commands in categories:
            guide = _clean_guide(cog)
            if not guide:
                continue
            cat_l = cat_name.lower()
            guide_l = guide.lower()
            score = 0.0
            if exact and exact == cat_l:
                score += 6.0
            for word in words:
                score += 4.0 * (word in cat_l) + 0.5 * min(guide_l.count(word), 6)
            if score > 0:
                category_hits.append((score, cat_name, _snippet(guide, words)))
        category_hits.sort(key=lambda item: (-item[0], item[1]))
        out_categories = [
            {"category": cat_name, "has_guide": True, "snippet": snippet, "score": round(score, 2)}
            for score, cat_name, snippet in category_hits[:cap]
        ]
        return {"commands": out_commands, "categories": out_categories}

    def _score_command(self, cmd: CommandListener, words: list[str], exact: str) -> float:
        """Score one command against the search words and the exact query."""
        name_l = cmd.name.lower()
        aliases_l = [alias.lower() for alias in cmd.aliases]
        alias_blob = " ".join(aliases_l)
        short_l = (cmd.short_help or "").lower()
        help_l = (cmd.help or "").lower()
        visible_params = [p for p in cmd.parameters if not p.hidden]
        param_names_l = " ".join(p.name.lower() for p in visible_params)
        param_aliases_l = " ".join(alias.lower() for p in visible_params for alias in p.aliases)
        param_help_l = " ".join((p.help or "").lower() for p in visible_params)

        score = 0.0
        if exact and (exact == name_l or exact in aliases_l):
            score += 8.0
        for word in words:
            score += 6.0 * (word == name_l)
            score += 5.0 * (word in alias_blob)
            score += 3.0 * (word in short_l) + 0.75 * min(help_l.count(word), 5)
            score += 2.0 * (word in param_names_l) + 1.5 * (word in param_aliases_l)
            score += 1.0 * min(param_help_l.count(word), 4)
        return score
