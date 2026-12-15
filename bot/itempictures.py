"""The item pictures the public site shows on `/items`.

They come from RavenNest's public repository (MIT), which holds the website's
picture of every item in one folder, `<item name>.png`. Once a day
`keep_item_pictures` asks GitHub for that folder's file list, which gives each
file's git hash, and downloads only the pictures that are new or changed, one at
a time with a pause between them (the first time, about 1,600 in 11 minutes).
Each is shrunk to two WebP files (`SIZES`, in pixels) in `item-images`
next to `items.json`, named by the start of its hash (its "id"):

    item-images/5f59509f17-80.webp     rows, the grid and tiers, ingredients
    item-images/5f59509f17-256.webp    the item window
    item-images/index.json             {"steel-helmet.png": "5f59509f17"}

`bot/itemref.py` puts the ids in `items.json` (`im`), and the site serves the
files at `/items/img/` (`web/app.py`). A changed picture gets a new name, so
browsers can keep them for good; the old files stay, for pages still open.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import quote

import aiohttp

from bot.clients.session import get_keepalive_session
from ravenpy import ravenpy
from ravenpy.ravenpy import Item
from utils.atomicfile import replace_text

logger = logging.getLogger(__name__)

_REPO = "zerratar/RavenNest"
_BRANCH = "master"
_FOLDER = "src/RavenNest.Blazor/wwwroot/imgs/items"
LIST_URL = f"https://api.github.com/repos/{_REPO}/git/trees/{_BRANCH}:{_FOLDER}"
FILE_URL = f"https://raw.githubusercontent.com/{_REPO}/{_BRANCH}/{_FOLDER}"

PICTURES_DIR_NAME = "item-images"
INDEX_NAME = "index.json"
SIZES = (80, 256)
ID_LENGTH = 10
# A picture's file name on the site.
PICTURE_FILE_RE = re.compile(rf"^[0-9a-f]{{{ID_LENGTH}}}-(?:{'|'.join(map(str, SIZES))})\.webp$")

LIST_INTERVAL_S = 24 * 3600.0
CHECK_INTERVAL_S = 300.0
RETRY_S = 3600.0
# Between downloads, to go easy on GitHub.
DOWNLOAD_DELAY_S = 0.2
MAX_PICTURE_BYTES = 10_000_000
# The index is saved after this many, so the first pictures needn't wait for the last.
_SAVE_EVERY = 100
_TIMEOUT = aiohttp.ClientTimeout(total=60)


def picture_names(item: Item) -> tuple[str, str]:
    """The files that can hold an item's picture, best first (RavenNest's `ItemService.GetItemImage`)."""
    return item.name.lower().replace("'", "").replace(" ", "-") + ".png", f"{item.id}.png"


def pictures_dir(items_path: str | os.PathLike[str]) -> Path:
    """The pictures' folder, next to `items.json`."""
    return Path(items_path).parent / PICTURES_DIR_NAME


def load_picture_ids(folder: str | os.PathLike[str]) -> dict[str, str]:
    """Each saved picture's id by its file name in the repository; empty when there are none."""
    try:
        data = json.loads((Path(folder) / INDEX_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning("Couldn't read the item pictures' index in %s", folder, exc_info=True)
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def picture_id(item: Item, ids: Mapping[str, str]) -> str | None:
    """The id of an item's picture in `ids` (`load_picture_ids`), or None."""
    return next((ids[name] for name in picture_names(item) if name in ids), None)


def git_hash(data: bytes) -> str:
    """The hash git (and so GitHub's file list) gives a file with this content."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def shrink(data: bytes, size: int) -> bytes:
    """A PNG as a WebP at most `size` pixels on a side, framed as it was. Raises when it's not a picture."""
    from PIL import Image

    with Image.open(io.BytesIO(data), formats=("PNG",)) as source:
        picture = source.convert("RGBA")
    picture.thumbnail((size, size), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    picture.save(out, "WEBP", quality=85, method=4)
    return out.getvalue()


class ItemPictures:
    """Keeps a folder of shrunk item pictures up to date with RavenNest's repository.

    Args:
        folder: Where the pictures and their index go (`pictures_dir`).
        list_url: GitHub's file list of the pictures' folder.
        file_url: What a file's name is added to for its download.
        delay: Seconds between downloads.
    """

    def __init__(self, folder: str | os.PathLike[str], *, list_url: str = LIST_URL, file_url: str = FILE_URL,
                 delay: float = DOWNLOAD_DELAY_S):
        self.folder = Path(folder)
        self.list_url = list_url
        self.file_url = file_url
        self.delay = delay
        # The repository's files: name -> (git hash, bytes), and when they were listed.
        self._listed: dict[str, tuple[str, int]] = {}
        self._listed_at: float | None = None
        # Hashes that turned out not to be usable pictures: not asked for again.
        self._bad: set[str] = set()

    async def sync(self, items: Iterable[Item]) -> int:
        """Downloads the items' pictures that are new or changed.

        Returns:
            How many were saved. What was saved before an error is kept.

        Raises:
            aiohttp.ClientError, TimeoutError: GitHub can't be reached or refused.
        """
        if self._listed_at is None or time.monotonic() - self._listed_at >= LIST_INTERVAL_S:
            self._listed = await self._list()
            self._listed_at = time.monotonic()
        names = {name for item in items for name in picture_names(item) if name in self._listed}
        ids = await asyncio.to_thread(self._saved)
        saved = 0
        try:
            for name in sorted(names):
                sha, size = self._listed[name]
                if ids.get(name) == sha[:ID_LENGTH] or sha in self._bad or size > MAX_PICTURE_BYTES:
                    continue
                if await self._fetch(name, sha):
                    ids[name] = sha[:ID_LENGTH]
                    saved += 1
                    if saved % _SAVE_EVERY == 0:
                        await asyncio.to_thread(self._save_index, ids)
                await asyncio.sleep(self.delay)
        finally:
            if saved % _SAVE_EVERY:
                await asyncio.to_thread(self._save_index, ids)
        return saved

    async def _list(self) -> dict[str, tuple[str, int]]:
        async with get_keepalive_session().get(self.list_url, timeout=_TIMEOUT) as response:
            response.raise_for_status()
            data = await response.json()
        return {f["path"]: (f["sha"], f.get("size", 0)) for f in data["tree"] if f["type"] == "blob"}

    async def _fetch(self, name: str, sha: str) -> bool:
        async with get_keepalive_session().get(f"{self.file_url}/{quote(name)}", timeout=_TIMEOUT) as response:
            if response.status == 404:
                return False
            response.raise_for_status()
            data = await response.read()
        if git_hash(data) != sha:
            # Changed since the list, or a cached copy from before it: tried again at the next check.
            return False
        try:
            await asyncio.to_thread(self._save, data, sha[:ID_LENGTH])
        except Exception:
            logger.warning("Couldn't use the item picture %s", name, exc_info=True)
            self._bad.add(sha)
            return False
        return True

    def _save(self, data: bytes, pid: str) -> None:
        # Nothing refers to these files until the index does, so they needn't appear all at once.
        self.folder.mkdir(parents=True, exist_ok=True)
        for size in SIZES:
            (self.folder / f"{pid}-{size}.webp").write_bytes(shrink(data, size))

    def _saved(self) -> dict[str, str]:
        """The index, without pictures whose files are gone."""
        try:
            files = set(os.listdir(self.folder))
        except FileNotFoundError:
            return {}
        return {name: pid for name, pid in load_picture_ids(self.folder).items()
                if all(f"{pid}-{size}.webp" in files for size in SIZES)}

    def _save_index(self, ids: Mapping[str, str]) -> None:
        replace_text(self.folder / INDEX_NAME, json.dumps(ids, indent=0, sort_keys=True), prefix=".index.")


async def keep_item_pictures(interval: float = CHECK_INTERVAL_S) -> None:
    """Keeps the site's item pictures up to date; returns at once when the site isn't set up.

    New items get their picture at the next check (every `interval` seconds) if
    the day's file list has it, else once the next list does.
    """
    from bot.itemref import publish_site_items, site_item_paths

    paths = site_item_paths()
    if paths is None:
        return
    try:
        import PIL  # noqa: F401
    except ImportError:
        logger.error("No item pictures for the site: Pillow isn't installed (run `uv sync`)")
        return
    pictures = ItemPictures(pictures_dir(paths[0]))
    while True:
        wait = interval
        try:
            if saved := await pictures.sync(ravenpy.get_all_items()):
                logger.info("Saved %d item pictures", saved)
                await publish_site_items()
        except (aiohttp.ClientError, TimeoutError) as e:
            logger.warning("Couldn't get the item pictures from GitHub, trying again in an hour: %s", e)
            wait = RETRY_S
        except Exception:
            logger.exception("Couldn't update the item pictures, trying again in an hour")
            wait = RETRY_S
        await asyncio.sleep(wait)
