"""Published `!ask` documents on disk, shared by the bot and the site.

The bot saves each published `DraftDocument` as `<docs_dir>/<doc_id>.json`, and
the site (`web/`) renders it at `/d/<doc_id>`. A document's id is its own random
16-hex token, unrelated to the `!ask` thread or session: the JSON never holds a
thread id, session id or Twitch user, so a document link reveals nothing about
the conversation it came from. Publishing again with the same id updates the
document in place (its link stays the same, and its revision goes up).

Every earlier revision is kept as `<docs_dir>/versions/<doc_id>/<revision>.json`
(the same format) until the document itself expires, for the site's history,
revision and diff pages.

This module also holds the formats both sides check: widget ids and libraries,
and the `chart` fence's JSON spec (`validate_chart_spec`).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DOC_ID_RE = re.compile(r"^[0-9a-f]{16}$")
VERSIONS_DIR = "versions"
_REVISION_FILE_RE = re.compile(r"^([1-9][0-9]{0,8})\.json$")
WIDGET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
# The libraries a widget may ask for, served from the site's `/static/vendor/`.
WIDGET_LIBS = ("chart", "katex")
WIDGET_MIN_HEIGHT = 80
WIDGET_MAX_HEIGHT = 2400
WIDGET_DEFAULT_HEIGHT = 360
MAX_TITLE_CHARS = 80

CHART_TYPES = ("bar", "line", "pie", "doughnut", "scatter", "radar")
CHART_MIN_HEIGHT = 160
CHART_MAX_HEIGHT = 800
CHART_DEFAULT_HEIGHT = 320
CHART_MAX_DATASETS = 12
CHART_MAX_POINTS = 1000
CHART_MAX_TEXT = 200
_CHART_KEYS = frozenset({"type", "title", "labels", "datasets", "x_label", "y_label", "stacked", "height"})
_DATASET_KEYS = frozenset({"label", "data", "color"})
_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_REPLACE_ATTEMPTS = 5


class ChartSpecError(ValueError):
    """A `chart` fence's JSON isn't a valid chart spec."""


@dataclass(frozen=True)
class PublishedWidget:
    """One interactive HTML widget of a published document.

    Attributes:
        id: The widget's id (`WIDGET_ID_RE`), referenced as `::widget[id]`.
        title: A short caption shown above the frame (may be empty).
        html: The widget's HTML fragment (the site wraps it in a page shell).
        height: The frame's starting height in CSS pixels.
        libs: The libraries the shell loads for it (from `WIDGET_LIBS`).
    """

    id: str
    title: str
    html: str
    height: int = WIDGET_DEFAULT_HEIGHT
    libs: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        """The widget as JSON-safe data."""
        return {"id": self.id, "title": self.title, "html": self.html, "height": self.height,
                "libs": list(self.libs)}

    @classmethod
    def from_json(cls, data: Any) -> PublishedWidget | None:
        """A widget from `to_json` data, or None if it isn't valid.

        Args:
            data: The decoded JSON object.

        Returns:
            The widget, or None.
        """
        if not isinstance(data, dict):
            return None
        wid = data.get("id")
        if not isinstance(wid, str) or not WIDGET_ID_RE.match(wid):
            return None
        return cls(
            id=wid,
            title=str(data.get("title") or "")[:MAX_TITLE_CHARS],
            html=str(data.get("html") or ""),
            height=clamp_widget_height(data.get("height")),
            libs=normalize_libs(data.get("libs")),
        )


@dataclass(frozen=True)
class PublishedDocument:
    """A published `!ask` document, as saved in `<doc_id>.json`.

    Attributes:
        id: The document's 16-hex id (`DOC_ID_RE`).
        title: The title (at most 80 characters).
        markdown: The document's Markdown.
        widgets: Its widgets, in the order they were added.
        created_at: When it was first published (ISO-8601 UTC).
        updated_at: When it was last published (ISO-8601 UTC).
        revision: 1 for the first publish, one more for each update.
    """

    id: str
    title: str
    markdown: str
    widgets: tuple[PublishedWidget, ...] = ()
    created_at: str = ""
    updated_at: str = ""
    revision: int = 1

    def widget(self, widget_id: str) -> PublishedWidget | None:
        """The widget with this id, or None."""
        return next((w for w in self.widgets if w.id == widget_id), None)

    def to_json(self) -> dict[str, Any]:
        """The document as JSON-safe data (schema `v: 1`)."""
        return {
            "v": SCHEMA_VERSION,
            "id": self.id,
            "title": self.title,
            "markdown": self.markdown,
            "widgets": [w.to_json() for w in self.widgets],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "revision": self.revision,
        }

    @classmethod
    def from_json(cls, data: Any) -> PublishedDocument | None:
        """A document from `to_json` data, or None if it isn't one.

        Args:
            data: The decoded JSON object.

        Returns:
            The document, or None.
        """
        if not isinstance(data, dict) or data.get("v") != SCHEMA_VERSION:
            return None
        doc_id = data.get("id")
        if not isinstance(doc_id, str) or not DOC_ID_RE.match(doc_id):
            return None
        widgets: list[PublishedWidget] = []
        for raw in data.get("widgets") or ():
            widget = PublishedWidget.from_json(raw)
            if widget is not None and all(w.id != widget.id for w in widgets):
                widgets.append(widget)
        revision = data.get("revision")
        return cls(
            id=doc_id,
            title=str(data.get("title") or "")[:MAX_TITLE_CHARS],
            markdown=str(data.get("markdown") or ""),
            widgets=tuple(widgets),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            revision=revision if isinstance(revision, int) and revision > 0 else 1,
        )


def clamp_widget_height(value: Any) -> int:
    """A widget height in pixels, clamped to 80-2400 (360 when it isn't a number)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return WIDGET_DEFAULT_HEIGHT
    return max(WIDGET_MIN_HEIGHT, min(WIDGET_MAX_HEIGHT, int(value)))


def normalize_libs(value: Any) -> tuple[str, ...]:
    """The known libraries named in `value`, lowercased, deduplicated, in `WIDGET_LIBS` order."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    wanted = {str(v).strip().lower() for v in value}
    return tuple(lib for lib in WIDGET_LIBS if lib in wanted)


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def new_doc_id() -> str:
    """A fresh random document id: 16 lowercase hex characters."""
    return secrets.token_hex(8)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class DocumentStore:
    """The folder of published documents: one `<doc_id>.json` file each.

    Only ids matching `DOC_ID_RE` ever become paths. Writes go to a temporary
    file first and replace the document atomically, so the site never reads a
    half-written one.

    Args:
        directory: The documents folder (created on the first save).
    """

    def __init__(self, directory: str | Path):
        self._root = Path(directory)
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        """The documents folder."""
        return self._root

    def path(self, doc_id: str) -> Path | None:
        """The file of a document id, or None if the id isn't valid."""
        if not isinstance(doc_id, str) or not DOC_ID_RE.match(doc_id):
            return None
        return self._root / f"{doc_id}.json"

    def save(
        self,
        title: str,
        markdown: str,
        widgets: tuple[PublishedWidget, ...] | list[PublishedWidget] = (),
        *,
        doc_id: str | None = None,
    ) -> PublishedDocument:
        """Publish a document, or update the one with `doc_id` in place.

        Args:
            title: The title (trimmed to one line of 80 characters).
            markdown: The Markdown.
            widgets: The widgets, in order. Later duplicates of an id are dropped.
            doc_id: The id of an earlier publish to update. An invalid id is
                ignored and a new document is made. A valid id whose file has
                expired is published again under the same id.

        Returns:
            The saved document.
        """
        clean_title = " ".join(str(title or "").split())[:MAX_TITLE_CHARS]
        unique: list[PublishedWidget] = []
        for widget in widgets:
            if WIDGET_ID_RE.match(widget.id) and all(w.id != widget.id for w in unique):
                unique.append(widget)
        with self._lock:
            root = self._root
            root.mkdir(parents=True, exist_ok=True)
            existing = self.load(doc_id) if doc_id and DOC_ID_RE.match(doc_id) else None
            if doc_id and DOC_ID_RE.match(doc_id):
                new_id = doc_id
            else:
                new_id = new_doc_id()
                while (root / f"{new_id}.json").exists() or self._versions_dir(new_id).exists():
                    new_id = new_doc_id()
            versions = self._versions_dir(new_id)
            if existing is not None:
                kept = versions / f"{existing.revision}.json"
                if not kept.exists():
                    versions.mkdir(parents=True, exist_ok=True)
                    self._write(kept, existing)
            elif versions.exists():
                # An expired document published again under its old id starts a new history.
                shutil.rmtree(versions, ignore_errors=True)
            now = _now_iso()
            doc = PublishedDocument(
                id=new_id,
                title=clean_title,
                markdown=str(markdown or ""),
                widgets=tuple(unique),
                created_at=existing.created_at if existing is not None and existing.created_at else now,
                updated_at=now,
                revision=existing.revision + 1 if existing is not None else 1,
            )
            self._write(root / f"{new_id}.json", doc)
        return doc

    @staticmethod
    def _write(path: Path, doc: PublishedDocument) -> None:
        data = json.dumps(doc.to_json(), ensure_ascii=False, separators=(",", ":"))
        fd, tmp = tempfile.mkstemp(prefix=f".{doc.id}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                __ = f.write(data)
            # Windows refuses to replace a file another process has open (the site
            # reading it), so give it a few tries.
            for attempt in range(_REPLACE_ATTEMPTS):
                try:
                    os.replace(tmp, path)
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

    def load(self, doc_id: str) -> PublishedDocument | None:
        """The document with this id, or None if the id is invalid or it doesn't exist."""
        path = self.path(doc_id)
        if path is None:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        doc = PublishedDocument.from_json(data)
        return doc if doc is not None and doc.id == doc_id else None

    def stamp(self, doc_id: str) -> tuple[int, int] | None:
        """The document file's `(st_mtime_ns, st_size)`, or None if it doesn't exist."""
        path = self.path(doc_id)
        if path is None:
            return None
        return _stamp(path)

    # Earlier revisions

    def _versions_dir(self, doc_id: str) -> Path:
        return self._root / VERSIONS_DIR / doc_id

    def revision_path(self, doc_id: str, revision: int) -> Path | None:
        """The file of an earlier revision, or None if the id or revision isn't valid."""
        if (not isinstance(doc_id, str) or not DOC_ID_RE.match(doc_id) or isinstance(revision, bool)
                or not isinstance(revision, int) or revision < 1):
            return None
        return self._versions_dir(doc_id) / f"{revision}.json"

    def revisions(self, doc_id: str) -> list[int]:
        """The earlier revisions kept for a document, oldest first (the latest isn't among them)."""
        if not isinstance(doc_id, str) or not DOC_ID_RE.match(doc_id):
            return []
        try:
            names = os.listdir(self._versions_dir(doc_id))
        except OSError:
            return []
        out = [int(m.group(1)) for m in map(_REVISION_FILE_RE.match, names) if m is not None]
        return sorted(out)

    def revision_stamp(self, doc_id: str, revision: int) -> tuple[int, int] | None:
        """An earlier revision's file `(st_mtime_ns, st_size)`, or None if it isn't kept."""
        path = self.revision_path(doc_id, revision)
        return _stamp(path) if path is not None else None

    def load_revision(self, doc_id: str, revision: int) -> PublishedDocument | None:
        """An earlier revision of a document, or None if it isn't kept.

        Args:
            doc_id: The document id.
            revision: The revision number.

        Returns:
            The document as it was published at that revision.
        """
        path = self.revision_path(doc_id, revision)
        if path is None:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        doc = PublishedDocument.from_json(data)
        return doc if doc is not None and doc.id == doc_id and doc.revision == revision else None

    def cleanup(self, retention_days: int, *, now: datetime | None = None) -> int:
        """Delete documents not updated for `retention_days` days.

        A document counts as updated when its file was last written. Its
        earlier revisions go with it, as do revisions left without a document
        and temporary files older than a day.

        Args:
            retention_days: Days to keep a document after its last update (0 or
                less keeps everything).
            now: The current time, for tests.

        Returns:
            How many documents were deleted.
        """
        root = self._root
        if retention_days <= 0 or not root.is_dir():
            return 0
        current = now or datetime.now(UTC)
        cutoff = (current - timedelta(days=retention_days)).timestamp()
        tmp_cutoff = (current - timedelta(days=1)).timestamp()
        removed = 0
        for child in root.iterdir():
            try:
                if child.suffix == ".tmp" and child.name.startswith("."):
                    if child.stat().st_mtime < tmp_cutoff:
                        child.unlink()
                    continue
                if child.suffix != ".json" or not DOC_ID_RE.match(child.stem):
                    continue
                if child.stat().st_mtime < cutoff:
                    child.unlink()
                    removed += 1
            except OSError:
                logger.warning("Couldn't remove the old document %s", child.name, exc_info=True)
        self._cleanup_versions(tmp_cutoff)
        return removed

    def _cleanup_versions(self, tmp_cutoff: float) -> None:
        """Delete the revisions of documents that are gone, and old temporary files among them."""
        versions = self._root / VERSIONS_DIR
        if not versions.is_dir():
            return
        with self._lock:
            for folder in versions.iterdir():
                try:
                    if not folder.is_dir() or not DOC_ID_RE.match(folder.name):
                        continue
                    if not (self._root / f"{folder.name}.json").exists():
                        shutil.rmtree(folder)
                        continue
                    for child in folder.iterdir():
                        if (child.suffix == ".tmp" and child.name.startswith(".")
                                and child.stat().st_mtime < tmp_cutoff):
                            child.unlink()
                except OSError:
                    logger.warning("Couldn't clean up the revisions of %s", folder.name, exc_info=True)


# The `chart` fence


def _number(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _text(spec: dict[str, Any], key: str, limit: int = CHART_MAX_TEXT) -> str:
    value = spec.get(key)
    if value is None:
        return ""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise ChartSpecError(f"{key} must be a string")
    return str(value)[:limit]


def _point(value: Any, scatter: bool) -> Any:
    if value is None:
        return None
    if _number(value) and not scatter:
        return value
    if scatter:
        if isinstance(value, dict) and set(value) <= {"x", "y"} and _number(value.get("x")) and _number(value.get("y")):
            return {"x": value["x"], "y": value["y"]}
        if isinstance(value, (list, tuple)) and len(value) == 2 and all(_number(v) for v in value):
            return {"x": value[0], "y": value[1]}
        raise ChartSpecError('scatter points must use {"x": n, "y": n} or [x, y]')
    raise ChartSpecError("data values must be numbers or null")


def validate_chart_spec(spec: Any) -> dict[str, Any]:
    """Check a `chart` fence's spec and return it normalized.

    The spec holds only plain values (no code): `type` (one of `CHART_TYPES`),
    `labels`, `datasets` (each `label`, `data`, and an optional `#rgb` or
    `#rrggbb` `color`), and the optional `title`, `x_label`, `y_label`,
    `stacked` and `height`.

    Args:
        spec: The decoded JSON.

    Returns:
        The normalized spec, with every key present.

    Raises:
        ChartSpecError: Why the spec isn't valid.
    """
    if not isinstance(spec, dict):
        raise ChartSpecError("chart spec must be a JSON object")
    unknown = sorted(set(spec) - _CHART_KEYS)
    if unknown:
        raise ChartSpecError(f"unsupported fields: {', '.join(unknown)}")
    kind = spec.get("type")
    if kind not in CHART_TYPES:
        raise ChartSpecError(f"chart type must be one of: {', '.join(CHART_TYPES)}")
    scatter = kind == "scatter"
    labels_raw = spec.get("labels", [])
    if not isinstance(labels_raw, list):
        raise ChartSpecError("labels must be an array")
    if len(labels_raw) > CHART_MAX_POINTS:
        raise ChartSpecError(f"too many labels (max {CHART_MAX_POINTS})")
    labels: list[str] = []
    for label in labels_raw:
        if not isinstance(label, (str, int, float)) or isinstance(label, bool):
            raise ChartSpecError("labels must be strings or numbers")
        labels.append(str(label)[:CHART_MAX_TEXT])
    datasets_raw = spec.get("datasets")
    if not isinstance(datasets_raw, list) or not datasets_raw:
        raise ChartSpecError("datasets must be a non-empty array")
    if len(datasets_raw) > CHART_MAX_DATASETS:
        raise ChartSpecError(f"too many datasets (max {CHART_MAX_DATASETS})")
    datasets: list[dict[str, Any]] = []
    for raw in datasets_raw:
        if not isinstance(raw, dict):
            raise ChartSpecError("each dataset must be an object")
        extra = sorted(set(raw) - _DATASET_KEYS)
        if extra:
            raise ChartSpecError(f"unsupported dataset fields: {', '.join(extra)}")
        data = raw.get("data")
        if not isinstance(data, list) or not data:
            raise ChartSpecError("each dataset requires a non-empty data array")
        if len(data) > CHART_MAX_POINTS:
            raise ChartSpecError(f"too many points in dataset (max {CHART_MAX_POINTS})")
        if not scatter and labels and len(data) > len(labels):
            raise ChartSpecError("dataset has more data points than labels")
        color = raw.get("color")
        if color is not None and (not isinstance(color, str) or not _COLOR_RE.match(color)):
            raise ChartSpecError("color must be hex (#rgb or #rrggbb)")
        datasets.append({
            "label": _text(raw, "label"),
            "data": [_point(v, scatter) for v in data],
            "color": color,
        })
    if not scatter and not labels:
        raise ChartSpecError("labels are required for this chart type")
    stacked = spec.get("stacked", False)
    if not isinstance(stacked, bool):
        raise ChartSpecError("stacked must be a boolean")
    height = spec.get("height", CHART_DEFAULT_HEIGHT)
    if not _number(height):
        raise ChartSpecError("height must be a finite number")
    return {
        "type": kind,
        "title": _text(spec, "title"),
        "labels": labels,
        "datasets": datasets,
        "x_label": _text(spec, "x_label"),
        "y_label": _text(spec, "y_label"),
        "stacked": stacked,
        "height": max(CHART_MIN_HEIGHT, min(CHART_MAX_HEIGHT, int(height))),
    }


def parse_chart_spec(source: str) -> dict[str, Any]:
    """Decode and check a `chart` fence's JSON.

    Args:
        source: The fence's text.

    Returns:
        The normalized spec (`validate_chart_spec`).

    Raises:
        ChartSpecError: The JSON doesn't parse or isn't a valid spec.
    """
    try:
        spec = json.loads(source)
    except json.JSONDecodeError as e:
        raise ChartSpecError(f"malformed JSON ({e.msg} on line {e.lineno})") from None
    return validate_chart_spec(spec)
