"""Read-only Prometheus lookups for AI help.

The data agent (and the code researcher, which borrows its live-data tools) can
read historical Ravenfall metrics: exp rates, levels gained, dungeons and raids
finished, desync and item-count trends. Only metrics whose names start with one
of the allowed prefixes (`rf_` and `rf_ext_` by default) can be discovered or
queried, so host metrics (`windows_*`) and Prometheus's own (`go_*`,
`prometheus_*`, `scrape_*`, `up`) stay out of reach.

Only read endpoints are called: `/api/v1/query`, `/api/v1/query_range`,
`/api/v1/metadata`, `/api/v1/series` and `/api/v1/label/<label>/values`.
Errors never include the server's address, so the model can't repeat it in chat.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import threading
import time
from datetime import UTC, datetime
from typing import Any, Callable

import aiohttp

from bot.ai_help.client import ToolError
from bot.ai_help.types import Tool
from bot.clients.session import get_session

logger = logging.getLogger(__name__)

DEFAULT_ALLOWED_PREFIXES = ("rf_", "rf_ext_")
# Blocked even when the allowlist is explicitly empty.
INTERNAL_PREFIXES = ("prometheus_", "go_", "scrape_")
# Labels Prometheus adds that say which host and exporter a series came from.
INTERNAL_LABELS = frozenset({"instance", "job", "exported_instance", "exported_job"})
# Labels with one value per player: never listed unless asked for by name.
HIGH_CARDINALITY_LABELS = frozenset({
    "player_name", "player_id", "username", "user_name", "user_id", "id", "character_id", "char_id",
})
DEFAULT_TIMEOUT_SECONDS = 10
DEFAULT_MAX_RANGE_DAYS = 90
# Range queries return many points per series, so they stay small.
DEFAULT_MAX_SERIES = 25
HARD_MAX_SERIES = 50
# Instant queries return one sample per series, so a whole town's players (50-200) fit in one call.
DEFAULT_MAX_INSTANT_SERIES = 60
HARD_MAX_INSTANT_SERIES = 200
DEFAULT_MAX_POINTS = 120
DEFAULT_CACHE_SECONDS = 300
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
MAX_QUERY_CHARS = 1500
TARGET_POINTS = 48
MIN_STEP_SECONDS = 15
MAX_LOOKBACK_SECONDS = 7 * 86400
DEFAULT_RANGE_SECONDS = 3600
# A label whose values are listed by default must have at most this many.
SAMPLE_VALUES_MAX = 20
SERIES_LOOKUP_LIMIT = 10_000
MAX_METRIC_LIST = 200
ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

_NAME_RE = re.compile(r"^[A-Za-z_:][A-Za-z0-9_:]*$")
_LABEL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d|w|y)")
_DURATION_RE = re.compile(r"^(?:\d+(?:\.\d+)?(?:ms|s|m|h|d|w|y))+$")
_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400, "y": 365 * 86400}
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
    |(?P<comment>\#[^\n]*)
    |(?P<string>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`[^`]*`)
    |(?P<number>(?:\d|\.\d)[A-Za-z0-9_.]*)
    |(?P<ident>[A-Za-z_:][A-Za-z0-9_:]*)
    |(?P<op>=~|!~|!=|==|<=|>=|[{}()\[\],=<>+\-*/%^@:])
    """,
    re.VERBOSE | re.DOTALL,
)
_AGGREGATIONS = frozenset({
    "sum", "min", "max", "avg", "group", "stddev", "stdvar", "count", "count_values",
    "bottomk", "topk", "quantile", "limitk", "limit_ratio",
})
# Followed by a parenthesised list of label names, not expressions.
_LABEL_LIST_KEYWORDS = frozenset({"by", "without", "on", "ignoring", "group_left", "group_right"})
_KEYWORDS = frozenset({"and", "or", "unless", "bool", "offset", "atan2", "inf", "nan"})
_REGEX_META = set(".^$*+?()[]{}|\\")


class PrometheusUnreachable(ToolError):
    """The server didn't answer (network error or timeout)."""


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime(ISO_FORMAT)


def parse_duration(value: str) -> float:
    """Seconds in a Prometheus-style duration such as `30m`, `6h`, `1h30m` or `7d`.

    Raises:
        ToolError: The text isn't a positive duration.
    """
    text = str(value or "").strip().lower()
    if not _DURATION_RE.match(text):
        raise ToolError(f"{value!r} is not a duration. Use forms like 30m, 6h, 24h, 7d.")
    seconds = sum(float(n) * _UNIT_SECONDS[unit] for n, unit in _DURATION_PART_RE.findall(text))
    if seconds <= 0:
        raise ToolError(f"{value!r} must be longer than zero.")
    return seconds


def parse_time(value: str | None, now: float) -> float:
    """A Unix timestamp from ISO-8601 UTC, `now`, a relative offset (`-1h`, `now-30m`) or Unix seconds.

    Raises:
        ToolError: The text isn't a time.
    """
    if value is None:
        return now
    text = str(value).strip()
    if not text or text.lower() == "now":
        return now
    lowered = text.lower()
    if lowered.startswith("now"):
        lowered = lowered[3:].strip()
    if lowered.startswith("-") or lowered.startswith("+"):
        sign = -1 if lowered[0] == "-" else 1
        return now + sign * parse_duration(lowered[1:].strip())
    try:
        number = float(text)
    except ValueError:
        pass
    else:
        if math.isfinite(number) and number > 0:
            return number
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        raise ToolError(
            f"{value!r} is not a time. Use ISO-8601 UTC (2026-12-09T00:00:00Z), 'now', or an offset like -6h."
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _clean_number(value: Any) -> float | int | None:
    """A JSON-safe sample value: None for NaN and infinities, ints for whole numbers."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    number = float(f"{number:.10g}")
    if number.is_integer() and abs(number) < 2**53:
        return int(number)
    return number


def _unquote(token: str) -> str:
    """The text of a PromQL string literal (escapes JSON doesn't know are kept as written)."""
    if token.startswith('"'):
        try:
            return str(json.loads(token))
        except ValueError:
            return token[1:-1]
    if token.startswith("'"):
        return token[1:-1].replace("\\'", "'")
    return token[1:-1]


class PrometheusReader:
    """Reads allowlisted metrics from Prometheus. Safe to share across event loops.

    Args:
        base_url: The Prometheus server, like `http://host:9090`.
        timeout_seconds: Prometheus's own query timeout; the HTTP request gets 2 s more.
        max_range_days: The longest range a query may cover.
        max_series: Series a range query returns by default and at most (capped at `HARD_MAX_SERIES`).
        max_instant_series: Series an instant query returns at most (capped at
            `HARD_MAX_INSTANT_SERIES`, and never below `max_series`). Instant queries return
            `DEFAULT_MAX_INSTANT_SERIES` by default.
        max_points: Points per series in a range query.
        cache_seconds: How long metric lists and label lookups are cached.
        max_bytes: The largest response body read.
        allowed_prefixes: Metric name prefixes that may be read. Empty allows every
            metric except Prometheus's internal ones.
        clock: Wall-clock time (tests).
        monotonic: Cache clock (tests).
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: int | float = DEFAULT_TIMEOUT_SECONDS,
        max_range_days: int = DEFAULT_MAX_RANGE_DAYS,
        max_series: int = DEFAULT_MAX_SERIES,
        max_instant_series: int = HARD_MAX_INSTANT_SERIES,
        max_points: int = DEFAULT_MAX_POINTS,
        cache_seconds: int | float = DEFAULT_CACHE_SECONDS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        allowed_prefixes: tuple[str, ...] = DEFAULT_ALLOWED_PREFIXES,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        base = str(base_url or "").strip().rstrip("/")
        if not base:
            raise ValueError("PrometheusReader needs a base URL")
        self.base_url = base
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.max_range_days = max(1, int(max_range_days))
        self.max_series = max(1, min(int(max_series), HARD_MAX_SERIES))
        self.max_instant_series = max(self.max_series, min(int(max_instant_series), HARD_MAX_INSTANT_SERIES))
        self.max_points = max(2, int(max_points))
        self.cache_seconds = max(0.0, float(cache_seconds))
        self.max_bytes = max(1024, int(max_bytes))
        self.allowed_prefixes = tuple(p.strip() for p in allowed_prefixes if p and p.strip())
        self.clock = clock
        self.monotonic = monotonic
        self._cache: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    # Allowlist

    def allowed(self, name: str) -> bool:
        """Whether a metric name may be read."""
        if self.allowed_prefixes:
            return name.startswith(self.allowed_prefixes)
        return not name.startswith(INTERNAL_PREFIXES)

    def _prefix_text(self) -> str:
        if self.allowed_prefixes:
            return ", ".join(f"{p}*" for p in self.allowed_prefixes)
        return "anything except " + ", ".join(f"{p}*" for p in INTERNAL_PREFIXES)

    def _refuse(self, name: str) -> ToolError:
        return ToolError(f"Metric {name!r} isn't available. Only these metrics can be read: {self._prefix_text()}.")

    def _check_name_regex(self, pattern: str) -> None:
        """A `__name__=~` regex must only match allowed names: each alternative starts with an allowed prefix."""
        if not self.allowed_prefixes:
            # Without an allowlist we can't prove what a regex matches, so refuse ones
            # that could reach Prometheus's own metrics.
            raise ToolError("Regex matches on the metric name aren't allowed; name the metric.")
        for alternative in pattern.split("|"):
            literal = ""
            for char in alternative:
                if char in _REGEX_META:
                    if char in ("?", "*", "{") and literal:
                        # Quantifiers can match 0 occurrences of the preceding literal char.
                        literal = literal[:-1]
                    break
                literal += char
            if not literal.startswith(self.allowed_prefixes):
                raise ToolError(
                    f"The metric name regex {pattern!r} could match metrics outside {self._prefix_text()}. "
                    "Start every alternative with an allowed prefix, e.g. __name__=~\"rf_dungeons.*\"."
                )

    def validate_query(self, query: str) -> str:
        """Checks a PromQL expression and returns it stripped.

        Every metric it reads (bare names, quoted names and `__name__` matchers) must be
        allowed, and every selector must name its metric, so a query can't scan all series.

        Raises:
            ToolError: The query is empty, too long, or reads something it may not.
        """
        text = str(query or "").strip()
        if not text:
            raise ToolError("The query is empty.")
        if len(text) > MAX_QUERY_CHARS:
            raise ToolError(f"The query is too long ({len(text)} characters, at most {MAX_QUERY_CHARS}).")
        if _CONTROL_RE.search(text):
            raise ToolError("The query contains control characters.")

        tokens: list[tuple[str, str]] = []
        pos = 0
        while pos < len(text):
            match = _TOKEN_RE.match(text, pos)
            if match is None:
                raise ToolError(f"Couldn't read the query near {text[pos:pos + 20]!r}.")
            kind = match.lastgroup or ""
            if kind not in ("ws", "comment"):
                tokens.append((kind, match.group(0)))
            pos = match.end()

        def next_token(index: int) -> tuple[str, str] | None:
            return tokens[index + 1] if index + 1 < len(tokens) else None

        i = 0
        bracket_depth = 0
        while i < len(tokens):
            kind, value = tokens[i]
            if value == "[":
                bracket_depth += 1
            elif value == "]":
                bracket_depth = max(0, bracket_depth - 1)
            elif bracket_depth:
                pass  # Ranges and subquery steps hold only durations.
            elif kind == "ident":
                lowered = value.lower()
                after = next_token(i)
                if lowered in _LABEL_LIST_KEYWORDS:
                    if after is not None and after[1] == "(":
                        i = self._skip_parens(tokens, i + 1)
                        continue
                elif lowered in _KEYWORDS or lowered in _AGGREGATIONS:
                    pass
                elif after is not None and after[1] == "(":
                    pass  # A function call.
                else:
                    if not self.allowed(value):
                        raise self._refuse(value)
                    if after is not None and after[1] == "{":
                        i = self._check_selector(tokens, i + 1, named=True)
                        continue
            elif value == "{":
                i = self._check_selector(tokens, i, named=False)
                continue
            i += 1
        return text

    @staticmethod
    def _skip_parens(tokens: list[tuple[str, str]], start: int) -> int:
        depth = 0
        for index in range(start, len(tokens)):
            if tokens[index][1] == "(":
                depth += 1
            elif tokens[index][1] == ")":
                depth -= 1
                if depth == 0:
                    return index + 1
        return len(tokens)

    def _check_selector(self, tokens: list[tuple[str, str]], start: int, *, named: bool) -> int:
        """Checks the `{...}` matchers at `start`; returns the index after the closing brace."""
        index = start + 1
        has_name = named
        while index < len(tokens) and tokens[index][1] != "}":
            kind, value = tokens[index]
            if kind == "string":
                # Prometheus 3 lets a quoted metric name stand alone in the braces.
                following = tokens[index + 1][1] if index + 1 < len(tokens) else ""
                if following in ("=", "!=", "=~", "!~"):
                    label = _unquote(value)
                else:
                    name = _unquote(value)
                    if not self.allowed(name):
                        raise self._refuse(name)
                    has_name = True
                    index += 1
                    continue
            elif kind == "ident":
                label = value
            else:
                index += 1
                continue
            op = tokens[index + 1][1] if index + 1 < len(tokens) else ""
            raw = tokens[index + 2] if index + 2 < len(tokens) else ("", "")
            if label == "__name__":
                if raw[0] != "string":
                    raise ToolError("Couldn't read the __name__ matcher.")
                matched = _unquote(raw[1])
                if op == "=":
                    if not self.allowed(matched):
                        raise self._refuse(matched)
                    has_name = True
                elif op == "=~":
                    self._check_name_regex(matched)
                    has_name = True
                else:
                    raise ToolError("Negative matchers on __name__ aren't allowed; name the metric.")
            index += 3
        if not has_name:
            raise ToolError(
                "Every selector must name its metric (like rf_dungeons_total{session=\"town\"}); "
                "scanning all metrics isn't allowed."
            )
        return index + 1

    # HTTP

    async def _request(
        self,
        method: str,
        path: str,
        *,
        data: dict[str, Any] | list[tuple[str, str]] | None = None,
        params: dict[str, Any] | list[tuple[str, str]] | None = None,
    ) -> tuple[Any, Any, Any]:
        """Sends one read request.

        Returns:
            The answer's `data`, `warnings` and `infos`.

        Raises:
            PrometheusUnreachable: No answer (network error or timeout).
            ToolError: An error answer, a non-200 status, or a body over `max_bytes`.
        """
        url = self.base_url + path
        try:
            async with get_session().request(
                method, url, data=data, params=params,
                timeout=aiohttp.ClientTimeout(total=self.timeout_seconds + 2),
            ) as response:
                status = response.status
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > self.max_bytes:
                        raise ToolError(
                            "The result is too large. Aggregate it (sum by (...), topk(...)), "
                            "filter by labels, or use a shorter range or larger step."
                        )
                    chunks.append(chunk)
        except ToolError:
            raise
        except asyncio.TimeoutError:
            logger.warning("Prometheus request %s timed out", path)
            raise PrometheusUnreachable(
                "The metrics server took too long to answer. Try a smaller query or range."
            ) from None
        except (aiohttp.ClientError, OSError) as exc:
            logger.warning("Prometheus request %s failed: %r", path, exc)
            raise PrometheusUnreachable("Prometheus is unreachable right now.") from None

        body = b"".join(chunks)
        try:
            payload = json.loads(body.decode("utf-8", "replace")) if body else None
        except ValueError:
            payload = None
        if isinstance(payload, dict) and payload.get("status") == "error":
            error_type = str(payload.get("errorType") or "error")
            error = str(payload.get("error") or "unknown error").replace(self.base_url, "<prometheus>")
            raise ToolError(f"Query error ({error_type}): {error[:500]}")
        if status != 200 or not isinstance(payload, dict) or payload.get("status") != "success":
            logger.warning("Prometheus request %s answered HTTP %s", path, status)
            raise ToolError(f"The metrics server answered HTTP {status}; try again later." if status != 200
                            else "The metrics server sent an unreadable answer.")
        return payload.get("data"), payload.get("warnings"), payload.get("infos")

    # Cache

    def _cached(self, key: Any) -> Any:
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            if self.monotonic() >= entry[0]:
                __ = self._cache.pop(key, None)
                return None
            return entry[1]

    def _store(self, key: Any, value: Any) -> None:
        if self.cache_seconds <= 0:
            return
        with self._lock:
            self._cache[key] = (self.monotonic() + self.cache_seconds, value)

    # Discovery

    async def metric_catalog(self) -> dict[str, dict[str, Any]]:
        """Allowed metric names with their type and help, from metadata or the name list."""
        cached = self._cached("catalog")
        if cached is not None:
            return cached
        catalog: dict[str, dict[str, Any]] = {}
        try:
            data, _, _ = await self._request("GET", "/api/v1/metadata", params={"limit_per_metric": "1"})
        except PrometheusUnreachable:
            raise
        except ToolError:
            data = None
        if isinstance(data, dict):
            for name, entries in data.items():
                if not isinstance(name, str) or not self.allowed(name):
                    continue
                entry = entries[0] if isinstance(entries, list) and entries and isinstance(entries[0], dict) else {}
                catalog[name] = {"type": entry.get("type") or None, "help": entry.get("help") or None}
        if not catalog:
            names, _, _ = await self._request("GET", "/api/v1/label/__name__/values")
            for name in names if isinstance(names, list) else []:
                if isinstance(name, str) and self.allowed(name):
                    catalog[name] = {"type": None, "help": None}
        self._store("catalog", catalog)
        return catalog

    async def list_metrics(self, search: str | None = None, limit: int = 40) -> dict[str, Any]:
        """Allowed metrics whose name or help contains `search`."""
        catalog = await self.metric_catalog()
        needle = (search or "").strip().lower()
        names = sorted(
            name for name, meta in catalog.items()
            if not needle or needle in name.lower() or needle in str(meta.get("help") or "").lower()
        )
        limit = max(1, min(int(limit or 40), MAX_METRIC_LIST))
        result: dict[str, Any] = {
            "total": len(names),
            "metrics": [{"name": n, "type": catalog[n]["type"], "help": catalog[n]["help"]} for n in names[:limit]],
            "truncated": len(names) > limit,
        }
        if not names:
            result["note"] = "No matching metrics." if needle else "No metrics are available."
        return result

    def _check_metric(self, metric: str) -> str:
        name = str(metric or "").strip()
        if not _NAME_RE.match(name):
            raise ToolError(f"{metric!r} is not a metric name.")
        if not self.allowed(name):
            raise self._refuse(name)
        return name

    def _lookback(self, lookback: str | None) -> float:
        return min(parse_duration(lookback or "24h"), MAX_LOOKBACK_SECONDS)

    async def describe_metric(
        self,
        metric: str,
        *,
        label: str | None = None,
        search: str | None = None,
        lookback: str | None = "24h",
        limit: int = 40,
    ) -> dict[str, Any]:
        """A metric's type, help and labels, or the values of one of its labels.

        Values of per-player labels (`player_name`, `username`, ...) are only listed
        when that label is asked for.
        """
        name = self._check_metric(metric)
        span = self._lookback(lookback)
        catalog = await self.metric_catalog()
        meta = catalog.get(name, {"type": None, "help": None})
        limit = max(1, min(int(limit or 40), MAX_METRIC_LIST))
        now = self.clock()
        if label:
            label_name = str(label).strip()
            if not _LABEL_RE.match(label_name):
                raise ToolError(f"{label!r} is not a label name.")
            if label_name in INTERNAL_LABELS or label_name == "__name__":
                raise ToolError(f"The {label_name!r} label isn't available.")
            key = ("label", name, label_name, span)
            values = self._cached(key)
            if values is None:
                data, _, _ = await self._request(
                    "GET", f"/api/v1/label/{label_name}/values",
                    params=[("match[]", name), ("start", f"{now - span:.3f}"), ("end", f"{now:.3f}")],
                )
                values = sorted(str(v) for v in data) if isinstance(data, list) else []
                self._store(key, values)
            needle = (search or "").strip().lower()
            matched = [v for v in values if not needle or needle in v.lower()]
            return {
                "name": name, "type": meta["type"], "help": meta["help"], "label": label_name,
                "total": len(matched), "values": matched[:limit], "truncated": len(matched) > limit,
            }

        key = ("series", name, span)
        labels = self._cached(key)
        if labels is None:
            data, _, _ = await self._request(
                "POST", "/api/v1/series",
                data=[("match[]", name), ("start", f"{now - span:.3f}"), ("end", f"{now:.3f}"),
                      ("limit", str(SERIES_LOOKUP_LIMIT))],
            )
            seen: dict[str, set[str]] = {}
            count = 0
            for series in data if isinstance(data, list) else []:
                if not isinstance(series, dict):
                    continue
                count += 1
                for key_name, value in series.items():
                    if key_name == "__name__" or key_name in INTERNAL_LABELS:
                        continue
                    seen.setdefault(key_name, set()).add(str(value))
            labels = (count, {k: sorted(v) for k, v in seen.items()})
            self._store(key, labels)
        count, values_by_label = labels
        result: dict[str, Any] = {
            "name": name,
            "type": meta["type"],
            "help": meta["help"],
            "series_count": count,
            "labels": {k: len(v) for k, v in sorted(values_by_label.items())},
            "sample_values": {
                k: v for k, v in sorted(values_by_label.items())
                if k not in HIGH_CARDINALITY_LABELS and len(v) <= SAMPLE_VALUES_MAX
            },
        }
        hidden = sorted(k for k in values_by_label if k not in result["sample_values"])
        if hidden:
            result["note"] = (
                f"Values of {', '.join(hidden)} aren't listed (one per player or too many); "
                "pass label (and search) to look them up."
            )
        if not count:
            result["note"] = "No series of this metric in the lookback window."
        return result

    # Queries

    def _series_limit(self, max_series: int | None, mode: str = "range") -> int:
        """Series to return for a query.

        Args:
            max_series: The caller's request, or None for the mode's default.
            mode: `instant` (one sample per series, higher caps) or `range`.

        Returns:
            The number of series to keep.
        """
        if mode == "instant":
            cap = self.max_instant_series
            default = min(max(self.max_series, DEFAULT_MAX_INSTANT_SERIES), cap)
        else:
            cap = default = self.max_series
        if max_series is None:
            return default
        return max(1, min(int(max_series), cap))

    def _range(
        self,
        start: str | None,
        end: str | None,
        duration: str | None,
        step: str | None,
    ) -> tuple[float, float, float, str | None]:
        now = self.clock()
        end_ts = parse_time(end, now)
        if start and duration:
            raise ToolError("Pass start or duration, not both.")
        if start:
            start_ts = parse_time(start, now)
        else:
            start_ts = end_ts - (parse_duration(duration) if duration else DEFAULT_RANGE_SECONDS)
        if start_ts >= end_ts:
            raise ToolError("The range must start before it ends.")
        span = end_ts - start_ts
        if span > self.max_range_days * 86400:
            raise ToolError(f"Ask for at most {self.max_range_days} days at a time.")
        note = None
        minimum = math.ceil(span / self.max_points)
        if step:
            step_s = parse_duration(step)
            if span / step_s > self.max_points:
                step_s = float(max(minimum, MIN_STEP_SECONDS))
                note = f"step raised to {int(step_s)}s to stay within {self.max_points} points per series"
        else:
            step_s = float(max(MIN_STEP_SECONDS, math.ceil(span / TARGET_POINTS), minimum))
        return start_ts, end_ts, step_s, note

    async def query(
        self,
        query: str,
        *,
        mode: str = "instant",
        time_value: str | None = None,
        start: str | None = None,
        end: str | None = None,
        duration: str | None = None,
        step: str | None = None,
        max_series: int | None = None,
    ) -> dict[str, Any]:
        """Runs an instant or range PromQL query and returns compact, JSON-safe series."""
        expression = self.validate_query(query)
        mode = (mode or "instant").strip().lower()
        limit = self._series_limit(max_series, mode)
        timeout = f"{int(self.timeout_seconds)}s"
        notes: list[str] = []
        if mode == "instant":
            if start or duration or step:
                raise ToolError("start, duration and step are for mode='range'; use time for an instant query.")
            form: dict[str, str] = {"query": expression, "timeout": timeout}
            if time_value:
                form["time"] = f"{parse_time(time_value, self.clock()):.3f}"
            data, warnings, infos = await self._request("POST", "/api/v1/query", data=form)
        elif mode == "range":
            if time_value:
                raise ToolError("time is for instant queries; use start/end or duration for mode='range'.")
            start_ts, end_ts, step_s, step_note = self._range(start, end, duration, step)
            if step_note:
                notes.append(step_note)
            data, warnings, infos = await self._request("POST", "/api/v1/query_range", data={
                "query": expression, "start": f"{start_ts:.3f}", "end": f"{end_ts:.3f}",
                "step": f"{step_s:g}", "timeout": timeout,
            })
        else:
            raise ToolError("mode must be 'instant' or 'range'.")
        result = self._format(data, limit)
        if mode == "range":
            result["step_seconds"] = step_s
        if result.get("note"):
            notes.insert(0, result.pop("note"))
        if notes:
            result["note"] = "; ".join(notes)
        if warnings:
            result["warnings"] = [str(w)[:300] for w in warnings][:5]
        if infos:
            result["infos"] = [str(i)[:300] for i in infos][:5]
        return result

    @staticmethod
    def _labels(metric: Any) -> tuple[str | None, dict[str, str]]:
        if not isinstance(metric, dict):
            return None, {}
        name = metric.get("__name__")
        labels = {
            str(k): str(v) for k, v in sorted(metric.items())
            if k != "__name__" and k not in INTERNAL_LABELS
        }
        return (str(name) if name else None), labels

    def _format(self, data: Any, limit: int) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise ToolError("The metrics server sent an unreadable answer.")
        result_type = str(data.get("resultType") or "")
        raw = data.get("result")
        non_finite = 0

        def number(value: Any) -> float | int | None:
            nonlocal non_finite
            cleaned = _clean_number(value)
            if cleaned is None:
                non_finite += 1
            return cleaned

        def sample(pair: Any) -> tuple[float, float | int | None] | None:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                return None
            try:
                stamp = float(pair[0])
            except (TypeError, ValueError):
                return None
            return stamp, number(pair[1])

        if result_type in ("scalar", "string"):
            point = sample(raw)
            if point is None:
                return {"result_type": result_type, "series_count": 0, "series": [],
                        "note": "No matching data in that window."}
            value: Any = point[1] if result_type == "scalar" else str(raw[1])
            out: dict[str, Any] = {"result_type": result_type, "time": _iso(point[0]), "value": value}
            if result_type == "scalar" and value is None:
                out["note"] = "The value was NaN or infinite."
            return out

        if result_type not in ("vector", "matrix"):
            raise ToolError(f"Unexpected result type {result_type!r}.")
        items = raw if isinstance(raw, list) else []
        series: list[dict[str, Any]] = []
        points_truncated = False
        for item in items[:limit]:
            if not isinstance(item, dict):
                continue
            name, labels = self._labels(item.get("metric"))
            entry: dict[str, Any] = {}
            if name:
                entry["metric"] = name
            entry["labels"] = labels
            if result_type == "vector":
                point = sample(item.get("value"))
                if point is None:
                    continue
                entry["value"] = point[1]
                entry["time"] = _iso(point[0])
            else:
                values = [p for p in (sample(v) for v in item.get("values") or []) if p is not None]
                if len(values) > self.max_points:
                    values = values[-self.max_points:]
                    points_truncated = True
                finite = [(t, v) for t, v in values if v is not None]
                summary: dict[str, Any] = {"count": len(finite)}
                if finite:
                    numbers = [float(v) for _, v in finite]
                    summary.update({
                        "min": _clean_number(min(numbers)),
                        "max": _clean_number(max(numbers)),
                        "avg": _clean_number(sum(numbers) / len(numbers)),
                        "first": finite[0][1],
                        "last": finite[-1][1],
                        "first_utc": _iso(finite[0][0]),
                        "last_utc": _iso(finite[-1][0]),
                    })
                entry["summary"] = summary
                entry["points"] = [[_iso(t), v] for t, v in values]
            series.append(entry)

        out = {"result_type": result_type, "series_count": len(series), "series": series}
        total = len(items)
        notes: list[str] = []
        if total > limit:
            out["total_series"] = total
            out["truncated"] = True
            notes.append(
                f"Only {limit} of {total} series shown. Aggregate with sum by (...) or pick the top ones "
                "with topk(...), or filter by labels."
            )
        if not series and not total:
            notes.append("No matching data in that window.")
        if points_truncated:
            notes.append(f"Only the last {self.max_points} points of each series are shown.")
        if non_finite:
            out["non_finite_values"] = non_finite
            notes.append(f"{non_finite} NaN or infinite values are shown as null.")
        if notes:
            out["note"] = " ".join(notes)
        return out


def make_prometheus_tools(reader: PrometheusReader) -> list[Tool]:
    """Builds the `prometheus_metrics` and `prometheus_query` tools.

    Args:
        reader: The shared reader.

    Returns:
        The two tools, in a fixed order.
    """
    prefixes = ", ".join(f"{p}*" for p in reader.allowed_prefixes) or "non-internal"

    async def prometheus_metrics(
        search: str | None = None,
        metric: str | None = None,
        label: str | None = None,
        lookback: str | None = "24h",
        limit: int = 40,
    ) -> Any:
        if metric:
            return await reader.describe_metric(metric, label=label, search=search, lookback=lookback, limit=limit)
        if label:
            raise ToolError("Pass metric along with label.")
        return await reader.list_metrics(search, limit)

    async def prometheus_query(
        query: str,
        mode: str = "instant",
        time: str | None = None,
        start: str | None = None,
        end: str | None = None,
        duration: str | None = None,
        step: str | None = None,
        max_series: int | None = None,
    ) -> Any:
        return await reader.query(
            query, mode=mode, time_value=time, start=start, end=end,
            duration=duration, step=step, max_series=max_series,
        )

    string = {"type": "string"}
    return [
        Tool(
            "prometheus_metrics",
            f"Discover the recorded Ravenfall history metrics ({prefixes}). Without metric: list metrics "
            "whose name or help contains search. With metric: its type, help, labels and sample label "
            "values seen in lookback (per-player labels are not listed). With metric and label: that "
            "label's values, filtered by search.",
            {
                "type": "object",
                "properties": {
                    "search": {"type": "string", "description": "Substring of a metric name/help, or of label values."},
                    "metric": {"type": "string", "description": "A metric name to inspect."},
                    "label": {"type": "string", "description": "A label of metric whose values to list."},
                    "lookback": {"type": "string", "description": "How far back to look for labels, up to 7d. Default 24h."},
                    "limit": {"type": "integer", "description": "Maximum entries (1-200). Default 40."},
                },
            },
            prometheus_metrics,
        ),
        Tool(
            "prometheus_query",
            f"Run a read-only PromQL query over recorded Ravenfall history ({prefixes} metrics only). "
            "mode='instant' (default) evaluates at time (default now); mode='range' returns points "
            "between start and end (or the duration before end) with a per-series summary "
            "(count/min/max/avg/first/last). Times: ISO-8601 UTC, 'now', or offsets like -6h. "
            "Aggregate with sum by (...), topk(...), rate(...), increase(...) instead of pulling many series. "
            f"An instant query returns up to {reader.max_instant_series} series (one value each), so ask "
            "for every player in one call with max_series instead of sharding by name.",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "The PromQL expression."},
                    "mode": {"type": "string", "enum": ["instant", "range"]},
                    "time": {"type": "string", "description": "Instant query time. Default now."},
                    "start": string,
                    "end": {"type": "string", "description": "Range end. Default now."},
                    "duration": {"type": "string", "description": "Range length before end, like 6h or 7d (instead of start)."},
                    "step": {"type": "string", "description": "Range resolution, like 5m. Chosen automatically when omitted."},
                    "max_series": {"type": "integer", "description": (
                        f"Series to return. Instant: 1-{reader.max_instant_series}, default "
                        f"{reader._series_limit(None, 'instant')} (enough for a whole town's players in one "
                        f"call; don't split players into regex groups). Range: 1-{reader.max_series}."
                    )},
                },
                "required": ["query"],
            },
            prometheus_query,
        ),
    ]


PROMETHEUS_DATA_PROMPT = """Ravenfall history (prometheus_metrics, prometheus_query):
- Recorded metrics answer questions about the past and about rates: exp per hour, exp or levels
  gained over a period, dungeons/raids finished in a window, player counts, desync and item-count trends.
- rf_* metrics come from the game and name the town with session="<channel_name>"; rf_ext_* metrics
  come from the channelbot and name it with channel="<channel_name>".
- Key metrics:
  - rf_player_stat_experience_total{player_name, player_id, session, stat}: total exp per skill.
    Exp/hr: rate(...[10m]) * 3600. For total or combat exp, add stat!="health".
  - rf_player_stat_base_level{player_name, player_id, session, stat}: levels; increase(...[7d]) gives levels gained.
  - rf_dungeons_total{session}, rf_raid_total{session}: finished counts; use increase(...[24h]).
  - rf_ext_desync_seconds{channel}, rf_ext_total_item_count{channel},
    rf_ext_char_total_item_count{channel, username, id}.
- When unsure of a metric or label name, call prometheus_metrics first.
- Aggregate in the query (sum by (...), topk(...), rate(...), increase(...)) instead of pulling many raw
  series; work out totals and averages with compute on the [rN] result.
- One instant query covers a whole town's players (pass max_series up to 200): never split players
  into name or regex groups across several calls, and never copy rows by hand; read [rN] in compute.
- Report values in plain units (exp/hr, levels gained, dungeons/raids finished, seconds of desync).
  Never mention Prometheus, PromQL or metric names unless the question asked for technical details."""

PROMETHEUS_ORCHESTRATOR_PROMPT = """Ravenfall history:
- delegate_task(agent='data') can also answer history and rate questions: exp/hr and exp history,
  levels gained over a period, dungeons/raids finished over any window, player-count history,
  desync and item-count trends.
- In chat, say these in plain terms. Never say "Prometheus", "PromQL" or a raw metric name unless
  the caller asked for technical details."""

PROMETHEUS_RESEARCHER_PROMPT = """Recorded history (prometheus_metrics, prometheus_query, when listed):
- You can read recorded Ravenfall metrics (exp totals, levels, dungeon and raid counts) to cross-check
  observed rates and history against the formulas you find in the source code.
- The KB hygiene rule applies: never write metric values, a player's rates, or any transient or
  personal numbers into KB notes."""
