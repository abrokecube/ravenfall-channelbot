"""The `!help` command list as a page on the public site (`/help`).

The bot builds the list from its registered commands (`HelpCog.build_site_help`)
and saves it as `help.json` in the site's documents folder (`site_help_path`),
and the site (`web/help_render.py`) renders it at `/help` and `/help/all`. A
file rather than the push channel, so the page stays up while the bot is down.

The file holds the Markdown each part is shown with, the same blocks as the old
BorkedBin paste, so the site needs nothing from the command framework. Each
command is marked `restricted` when a plain viewer's `!help` wouldn't list it
(a mod, admin or owner check); `/help` leaves those out, `/help/all` badges them.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
HELP_FILE_NAME = "help.json"
_REPLACE_ATTEMPTS = 5
_ANCHOR_RE = re.compile(r"[^a-z0-9_-]+")


def anchor_id(text: str) -> str:
    """A lowercase anchor for a name: letters, digits, `_` and `-`."""
    return _ANCHOR_RE.sub("-", text.lower()).strip("-") or "x"


@dataclass(frozen=True)
class HelpCommand:
    """One command's entry.

    Attributes:
        id: Its anchor on the page (`/help#<id>`), unique on the page.
        name: The command name, without a prefix.
        display: `!name`, `?name` or `!name/?name`.
        aliases: Its aliases.
        summary: Its one-line description (plain text, for the contents and search).
        markdown: Its full entry, from `format_command_block`.
        restricted: Whether a plain viewer's `!help` hides it.
        limited_to: The titles of the checks that limit it, like `moderator`.
    """

    id: str
    name: str
    display: str
    aliases: tuple[str, ...] = ()
    summary: str = ""
    markdown: str = ""
    restricted: bool = False
    limited_to: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "display": self.display, "aliases": list(self.aliases),
                "summary": self.summary, "markdown": self.markdown, "restricted": self.restricted,
                "limited_to": list(self.limited_to)}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> HelpCommand:
        return cls(
            id=str(data["id"]), name=str(data["name"]), display=str(data.get("display") or data["name"]),
            aliases=tuple(str(a) for a in data.get("aliases") or ()), summary=str(data.get("summary") or ""),
            markdown=str(data.get("markdown") or ""), restricted=bool(data.get("restricted")),
            limited_to=tuple(str(t) for t in data.get("limited_to") or ()),
        )


@dataclass(frozen=True)
class HelpCategory:
    """A cog's commands.

    Attributes:
        id: Its anchor on the page.
        name: Its title, like `Item Exchange`.
        guide: The cog's `help_doc` Markdown, or empty.
        commands: Its commands, sorted by name.
    """

    id: str
    name: str
    guide: str = ""
    commands: tuple[HelpCommand, ...] = ()

    def visible(self, show_all: bool) -> tuple[HelpCommand, ...]:
        """The commands `/help` (False) or `/help/all` (True) shows."""
        return self.commands if show_all else tuple(c for c in self.commands if not c.restricted)

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "guide": self.guide,
                "commands": [c.to_json() for c in self.commands]}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> HelpCategory:
        return cls(id=str(data["id"]), name=str(data["name"]), guide=str(data.get("guide") or ""),
                   commands=tuple(HelpCommand.from_json(c) for c in data.get("commands") or ()))


@dataclass(frozen=True)
class HelpPage:
    """The whole command list.

    Attributes:
        prefixes: The command prefixes, like `("!", "?")`.
        categories: The categories with at least one command.
        updated_at: When the bot saved this version (ISO, UTC).
    """

    prefixes: tuple[str, ...]
    categories: tuple[HelpCategory, ...]
    updated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))

    def command(self, anchor: str) -> HelpCommand | None:
        for category in self.categories:
            for cmd in category.commands:
                if cmd.id == anchor:
                    return cmd
        return None

    def content_json(self) -> dict[str, Any]:
        """Everything but the time, to tell whether a new version changed anything."""
        return {"v": SCHEMA_VERSION, "prefixes": list(self.prefixes),
                "categories": [c.to_json() for c in self.categories]}

    def to_json(self) -> dict[str, Any]:
        return {**self.content_json(), "updated_at": self.updated_at}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> HelpPage:
        return cls(prefixes=tuple(str(p) for p in data.get("prefixes") or ("!",)),
                   categories=tuple(HelpCategory.from_json(c) for c in data.get("categories") or ()),
                   updated_at=str(data.get("updated_at") or ""))


def load_help(path: str | os.PathLike[str]) -> HelpPage | None:
    """The saved command list, or None when there's none or it can't be read."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Couldn't read the help page %s", path, exc_info=True)
        return None
    if not isinstance(data, dict) or data.get("v") != SCHEMA_VERSION:
        return None
    try:
        return HelpPage.from_json(data)
    except (KeyError, TypeError, ValueError):
        logger.warning("The help page %s is malformed", path, exc_info=True)
        return None


def help_stamp(path: str | os.PathLike[str]) -> tuple[int, int] | None:
    """The file's `(st_mtime_ns, st_size)`, or None if it doesn't exist."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def save_help(path: str | os.PathLike[str], page: HelpPage) -> bool:
    """Saves the command list unless the saved one has the same content.

    Args:
        path: The `help.json` path; its folder is created if needed.
        page: The command list.

    Returns:
        Whether the file was written.
    """
    target = Path(path)
    current = load_help(target)
    if current is not None and current.content_json() == page.content_json():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(page.to_json(), ensure_ascii=False, separators=(",", ":"))
    fd, tmp = tempfile.mkstemp(prefix=".help.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            __ = f.write(data)
        # Windows refuses to replace a file the site has open, so give it a few tries.
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, target)
                break
            except PermissionError:
                if attempt == _REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True
