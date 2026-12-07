"""A town's game log files (ravenfall.log and Player.log), for `!rflogs`.

The game writes both to Unity's persistentDataPath, `AppData\\LocalLow\\Shinobytes\\Ravenfall Legacy`
in the user profile, which for a sandboxed town is inside its Sandboxie box. On each start it moves
the last session's files to `ravenfall-prev.log` and `Player-prev.log` (UnityLogger.cs).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

LOG_FILES = ("ravenfall.log", "Player.log")
PREV_LOG_FILES = ("ravenfall-prev.log", "Player-prev.log")

# The game's persistentDataPath, relative to the user profile.
GAME_DATA_FOLDER = PureWindowsPath("AppData", "LocalLow", "Shinobytes", "Ravenfall Legacy")


def town_log_folder(box: str, *, log_folder: str | None, sandboxed_folder: str | None) -> Path | None:
    """The folder a town's game writes its logs to, or None when it can't be found.

    `log_folder` (RAVENFALL_SANDBOXED_LOG_FOLDER) wins. Otherwise the folder is found from the
    sandboxed game folder (RAVENFALL_SANDBOXED_FOLDER, like `C:\\Sandbox\\me\\{box}\\user\\current\\stuff\\Ravenfall`):
    its `user\\current` part is the sandbox's user profile. Both take `{box}` for the box name.
    """
    if not box:
        return None
    if log_folder:
        return Path(log_folder.replace("{box}", box))
    if not sandboxed_folder:
        return None
    parts = PureWindowsPath(sandboxed_folder.replace("{box}", box)).parts
    for i in range(len(parts) - 1):
        if parts[i].lower() == "user" and parts[i + 1].lower() == "current":
            return Path(PureWindowsPath(*parts[: i + 2]) / GAME_DATA_FOLDER)
    return None


@dataclass(frozen=True)
class GameLog:
    text: str
    size: int
    modified: datetime


def read_log(path: Path) -> GameLog:
    """Reads a whole log.

    The game has the file open while it runs, so it's opened for reading only and read as it is.
    Raises FileNotFoundError when there's no such log.
    """
    with open(path, "rb") as f:
        stat = os.fstat(f.fileno())
        data = f.read()
    return GameLog(
        text=data.decode("utf-8", errors="replace"),
        size=len(data),
        modified=datetime.fromtimestamp(stat.st_mtime, timezone.utc),
    )


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def paste_header(name: str, town: str, log: GameLog) -> str:
    """The first line of a log's paste: which file, which town, when it was last written, its size."""
    return " • ".join((
        name,
        town,
        f"last written {log.modified.strftime('%Y-%m-%d %H:%M:%S')} UTC",
        format_size(log.size),
    ))
