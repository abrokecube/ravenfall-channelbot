"""Run with: python -m unittest tests.test_ai_help_prometheus

Offline tests for AI help's read-only Prometheus access: `bot/prometheus.py`'s
URL handling, `PrometheusReader` queries, discovery and guardrails against a
loopback fake Prometheus, and the wiring into DataAgent, CodeResearcher,
Orchestrator, AiHelpService and `!aistatus`.
"""

from __future__ import annotations

import json
import socket
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from aiohttp import web
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from bot import prometheus as bot_prometheus
from bot.ai_help.client import ToolError
from bot.ai_help.data_agent import DataAgent
from bot.ai_help.kb import KBStore
from bot.ai_help.memory import MemoryStore
from bot.ai_help.orchestrator import Orchestrator
from bot.ai_help.prometheus import (
    DEFAULT_MAX_INSTANT_SERIES,
    HARD_MAX_INSTANT_SERIES,
    HARD_MAX_SERIES,
    PROMETHEUS_DATA_PROMPT,
    PROMETHEUS_ORCHESTRATOR_PROMPT,
    PROMETHEUS_RESEARCHER_PROMPT,
    PrometheusReader,
    make_prometheus_tools,
    parse_duration,
    parse_time,
)
from bot.ai_help.researcher import CodeResearcher, ResearchJob
from bot.ai_help.sandbox import SourceSandbox
from bot.ai_help.service import AiHelpService
from bot.ai_help.sync import SourceSyncer
from bot.ai_help.types import AskContext
from bot.clients.session import close_session
from bot.cogs import ai_help as ai_help_cog
from bot.cogs.ai_help import AiHelpCog
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import TwitchMessageEvent
from bot.commands.global_context import GlobalContext
from bot.config import ConfigError, Settings
from database.models import Base
from tests.ai_help_fakes import ScriptedClient, calls, text
from tests.async_case import AsyncTestCase
from tests.test_ai_help_agents import requester
from tests.test_channel_bugfixes import set_env

CTX = AskContext(
    caller_username="alice",
    caller_user_id="1001",
    caller_role="user",
    channel_name="town1",
    channel_id="100",
    is_managed_town=True,
    message_id="msg-1",
)
NOW = 1_796_774_400.0  # 2026-12-09T00:00:00Z
NOW_ISO = "2026-12-09T00:00:00Z"

Handler = Callable[[dict[str, Any]], Any]


def ok(data: Any, **extra: Any) -> tuple[int, dict[str, Any]]:
    return 200, {"status": "success", "data": data, **extra}


def vector(*items: tuple[dict[str, str], str], at: float = NOW) -> tuple[int, dict[str, Any]]:
    return ok({"resultType": "vector", "result": [{"metric": m, "value": [at, v]} for m, v in items]})


def matrix(*items: tuple[dict[str, str], list[tuple[float, str]]]) -> tuple[int, dict[str, Any]]:
    return ok({"resultType": "matrix", "result": [
        {"metric": m, "values": [[t, v] for t, v in values]} for m, values in items
    ]})


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FakePrometheus:
    """A loopback Prometheus that records each request and answers from `handlers`."""

    def __init__(self):
        self.handlers: dict[str, Handler] = {}
        self.requests: list[dict[str, Any]] = []
        self.runner: web.AppRunner | None = None
        self.url = ""

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    def paths(self) -> list[str]:
        return [r["path"] for r in self.requests]

    async def handle(self, request: web.Request) -> web.StreamResponse:
        form = await request.post() if request.method == "POST" else {}
        info = {
            "method": request.method,
            "path": request.path,
            "query": {k: request.query.getall(k) for k in request.query},
            "form": {k: form.getall(k) for k in form} if form else {},
        }
        self.requests.append(info)
        handler = self.handlers.get(request.path)
        if handler is None:
            return web.json_response({"status": "error", "errorType": "not_found", "error": "no route"}, status=404)
        out = handler(info)
        if isinstance(out, web.StreamResponse):
            return out
        status, payload = out
        if isinstance(payload, (bytes, str)):
            return web.Response(body=payload, status=status, content_type="text/html")
        return web.json_response(payload, status=status)


class PrometheusCase(AsyncTestCase):
    async def asyncSetUp(self):
        self.prom = FakePrometheus()
        await self.prom.start()
        self.mono = [0.0]

    async def asyncTearDown(self):
        await close_session()
        await self.prom.stop()

    def reader(self, **kwargs: Any) -> PrometheusReader:
        return PrometheusReader(self.prom.url + "/", clock=lambda: NOW, monotonic=lambda: self.mono[0], **kwargs)


# ---------------------------------------------------------------------------
# bot/prometheus.py
# ---------------------------------------------------------------------------


class BotPrometheusHelperTests(PrometheusCase):
    async def test_queries_are_url_encoded_and_trailing_slash_stripped(self):
        self.prom.handlers["/api/v1/query"] = lambda info: vector(({"a": "b"}, "1"))
        self.prom.handlers["/api/v1/query_range"] = lambda info: matrix(({"a": "b"}, [(NOW, "1")]))
        set_env(self, PROMETHEUS_URL=self.prom.url + "//")
        query = 'sum(rate(rf_x{a="1+2&b=3%"}[5m])) + 1'
        result = await bot_prometheus.get_prometheus_instant(query)
        self.assertEqual(result, [{"metric": {"a": "b"}, "value": [NOW, "1"]}])
        series = await bot_prometheus.get_prometheus_series(query, 600, 30)
        self.assertEqual(series[0]["values"], [[NOW, "1"]])
        instant, ranged = self.prom.requests
        self.assertEqual(instant["path"], "/api/v1/query")
        self.assertEqual(instant["query"]["query"], [query])
        self.assertEqual(ranged["path"], "/api/v1/query_range")
        self.assertEqual(ranged["query"]["query"], [query])
        self.assertEqual(ranged["query"]["step"], ["30"])
        start, end = float(ranged["query"]["start"][0]), float(ranged["query"]["end"][0])
        self.assertAlmostEqual(end - start, 600, places=3)

    async def test_unset_url_raises_a_clear_error(self):
        set_env(self, PROMETHEUS_URL="")
        with self.assertRaisesRegex(ConfigError, "PROMETHEUS_URL"):
            await bot_prometheus.get_prometheus_instant("rf_x")
        with self.assertRaisesRegex(ConfigError, "PROMETHEUS_URL"):
            await bot_prometheus.get_prometheus_series("rf_x", 60)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


class ParsingTests(unittest.TestCase):
    def test_durations(self):
        self.assertEqual(parse_duration("10m"), 600)
        self.assertEqual(parse_duration("6h"), 21600)
        self.assertEqual(parse_duration("7d"), 604800)
        self.assertEqual(parse_duration("1h30m"), 5400)
        self.assertEqual(parse_duration("500ms"), 0.5)
        for bad in ("", "10", "h", "-5m", "5 minutes", "1h 30m", "0s", "abc"):
            with self.subTest(bad), self.assertRaises(ToolError):
                parse_duration(bad)

    def test_times(self):
        self.assertEqual(parse_time(None, NOW), NOW)
        self.assertEqual(parse_time("now", NOW), NOW)
        self.assertEqual(parse_time("-1h", NOW), NOW - 3600)
        self.assertEqual(parse_time("now-30m", NOW), NOW - 1800)
        self.assertEqual(parse_time("-7d", NOW), NOW - 7 * 86400)
        self.assertEqual(parse_time(NOW_ISO, 0), NOW)
        self.assertEqual(parse_time("2026-12-09T00:00:00+00:00", 0), NOW)
        self.assertEqual(parse_time("2026-12-09T00:00:00", 0), NOW, "naive times are UTC")
        self.assertEqual(parse_time(str(NOW), 0), NOW)
        for bad in ("yesterday", "-1 hour", "2026-13-40"):
            with self.subTest(bad), self.assertRaises(ToolError):
                parse_time(bad, NOW)


# ---------------------------------------------------------------------------
# Query guardrails
# ---------------------------------------------------------------------------


class GuardrailTests(unittest.TestCase):
    def setUp(self):
        self.reader = PrometheusReader("http://prom.internal:9090")

    def test_allowed_queries(self):
        for query in (
            "rf_dungeons_total",
            'sum by (session) (increase(rf_dungeons_total{session="town1"}[24h]))',
            'topk(5, sum by (player_name) (rate(rf_player_stat_experience_total{stat!="health"}[10m])) * 3600)',
            "sum(rf_raid_total) by (session)",
            '{__name__="rf_raid_total"}',
            '{__name__=~"rf_dungeons.*"}',
            '{"rf_raid_total", session="town1"}',
            "rf_ext_desync_seconds / on(channel) group_left(username) rf_ext_char_total_item_count",
            "rf_dungeons_total offset 1h",
            "rf_dungeons_total @ end()",
            "rate(rf_dungeons_total[1h:5m])",
            "time()",
            'label_replace(rf_dungeons_total, "windows_dst", "$1", "session", "(.*)")',
            'count_values("windows_value", rf_dungeons_total)',
            'rf_dungeons_total{process="windows_cpu", job=~"go_.*"}',
            "rf_dungeons_total > bool 5 and rf_raid_total unless rf_ext_desync_seconds",
            "# comment mentioning windows_cpu\nrf_raid_total",
        ):
            with self.subTest(query):
                self.assertEqual(self.reader.validate_query(query), query.strip())

    def test_rejected_queries(self):
        for query, message in (
            ("", "empty"),
            ("   ", "empty"),
            ("rf_x + " * 300 + "rf_x", "too long"),
            ("rf_x\x00", "control"),
            ('{__name__=~".+"}', "could match"),
            ('{__name__=~".*"}', "could match"),
            ('{__name__=~"rf_?.*"}', "could match"),
            ('{__name__=~"rf_*.*"}', "could match"),
            ('{__name__=~"rf_{0,1}.*"}', "could match"),
            ('{__name__!=""}', "Negative"),
            ('{__name__!~"windows.*"}', "Negative"),
            ('{session="town1"}', "name its metric"),
            ("windows_process_working_set_private_bytes", "rf_\\*, rf_ext_\\*"),
            ("go_goroutines", "isn't available"),
            ("prometheus_tsdb_head_series", "isn't available"),
            ("scrape_duration_seconds", "isn't available"),
            ("up", "isn't available"),
            ("sum(rate(rf_x[5m])) + windows_cpu_time_total", "windows_cpu_time_total"),
            ("rf_x and on() up", "'up'"),
            ('{__name__="windows_cpu_time_total"}', "windows_cpu_time_total"),
            ('{__name__=~"rf_.*|windows_.*"}', "could match"),
            ('{__name__=~"(?i)RF_.*"}', "could match"),
            ('{"windows_cpu_time_total"}', "windows_cpu_time_total"),
            ('rf_x{__name__="go_goroutines"}', "go_goroutines"),
            ('rf_x{a="unterminated}', "Couldn't read"),
        ):
            with self.subTest(query[:60]):
                with self.assertRaisesRegex(ToolError, message):
                    self.reader.validate_query(query)

    def test_empty_allowlist_still_blocks_internal_metrics(self):
        reader = PrometheusReader("http://prom.internal:9090", allowed_prefixes=())
        self.assertEqual(reader.validate_query("windows_cpu_time_total"), "windows_cpu_time_total")
        for query in ("go_goroutines", "prometheus_build_info", "scrape_samples_scraped",
                      '{__name__="go_goroutines"}', '{__name__=~"win.*"}'):
            with self.subTest(query), self.assertRaises(ToolError):
                reader.validate_query(query)

    def test_requires_a_base_url(self):
        with self.assertRaises(ValueError):
            PrometheusReader(" / ")


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


class QueryTests(PrometheusCase):
    async def test_instant_vector_strips_internal_labels(self):
        self.prom.handlers["/api/v1/query"] = lambda info: vector(
            ({"__name__": "rf_dungeons_total", "instance": "10.0.0.5:9100", "job": "rf",
              "exported_instance": "x", "exported_job": "y", "session": "town1"}, "42"),
        )
        result = await self.reader().query("rf_dungeons_total", time_value="-1h")
        self.assertEqual(result, {
            "result_type": "vector",
            "series_count": 1,
            "series": [{"metric": "rf_dungeons_total", "labels": {"session": "town1"},
                        "value": 42, "time": NOW_ISO}],
        })
        request = self.prom.requests[0]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["form"]["query"], ["rf_dungeons_total"])
        self.assertEqual(request["form"]["timeout"], ["10s"])
        self.assertEqual(float(request["form"]["time"][0]), NOW - 3600)
        self.assertNotIn("10.0.0.5", json.dumps(result))

    async def test_form_encoding_survives_special_characters(self):
        self.prom.handlers["/api/v1/query"] = lambda info: vector()
        query = 'rf_x{session="a+b&c=d%20"} + 1'
        result = await self.reader().query(query)
        self.assertEqual(self.prom.requests[0]["form"]["query"], [query])
        self.assertEqual(result["series"], [])
        self.assertEqual(result["series_count"], 0)
        self.assertEqual(result["note"], "No matching data in that window.")

    async def test_scalar_and_non_finite_values(self):
        self.prom.handlers["/api/v1/query"] = lambda info: ok({"resultType": "scalar", "result": [NOW, "2.5"]})
        result = await self.reader().query("scalar(rf_x)")
        self.assertEqual(result, {"result_type": "scalar", "time": NOW_ISO, "value": 2.5})

        self.prom.handlers["/api/v1/query"] = lambda info: ok({"resultType": "scalar", "result": [NOW, "NaN"]})
        result = await self.reader().query("scalar(rf_x)")
        self.assertIsNone(result["value"])
        json.dumps(result, allow_nan=False)

        self.prom.handlers["/api/v1/query"] = lambda info: vector(
            ({"s": "a"}, "+Inf"), ({"s": "b"}, "-Inf"), ({"s": "c"}, "NaN"), ({"s": "d"}, "0.1234567890123"),
        )
        result = await self.reader().query("rf_x")
        self.assertEqual([s["value"] for s in result["series"]], [None, None, None, 0.123456789])
        self.assertEqual(result["non_finite_values"], 3)
        self.assertIn("null", result["note"])
        json.dumps(result, allow_nan=False)

    async def test_range_matrix_summary_and_points(self):
        start = NOW - 3 * 600
        self.prom.handlers["/api/v1/query_range"] = lambda info: matrix((
            {"__name__": "rf_ext_desync_seconds", "channel": "town1", "instance": "pc3:1"},
            [(start, "1"), (start + 600, "NaN"), (start + 1200, "3"), (start + 1800, "5")],
        ))
        result = await self.reader().query("rf_ext_desync_seconds", mode="range", duration="30m")
        series = result["series"][0]
        self.assertEqual(series["labels"], {"channel": "town1"})
        self.assertEqual(series["summary"], {
            "count": 3, "min": 1, "max": 5, "avg": 3, "first": 1, "last": 5,
            "first_utc": "2026-12-08T23:30:00Z", "last_utc": NOW_ISO,
        })
        self.assertEqual(series["points"][1], ["2026-12-08T23:40:00Z", None])
        self.assertEqual(result["non_finite_values"], 1)
        json.dumps(result, allow_nan=False)
        form = self.prom.requests[0]["form"]
        self.assertEqual(float(form["end"][0]), NOW)
        self.assertEqual(float(form["start"][0]), NOW - 1800)
        self.assertEqual(form["step"], ["38"], "ceil(1800 / 48) points")
        self.assertEqual(result["step_seconds"], 38)

    async def test_auto_step_and_max_points(self):
        self.prom.handlers["/api/v1/query_range"] = lambda info: matrix()
        reader = self.reader()
        await reader.query("rf_x", mode="range", duration="10m")
        self.assertEqual(self.prom.requests[-1]["form"]["step"], ["15"], "at least 15 s")
        await reader.query("rf_x", mode="range", duration="24h")
        self.assertEqual(self.prom.requests[-1]["form"]["step"], ["1800"])
        result = await reader.query("rf_x", mode="range", duration="24h", step="1m")
        self.assertEqual(self.prom.requests[-1]["form"]["step"], ["720"], "86400 / 120 points")
        self.assertIn("step raised to 720s", result["note"])
        await reader.query("rf_x", mode="range", duration="24h", step="1h")
        self.assertEqual(self.prom.requests[-1]["form"]["step"], ["3600"])
        await reader.query("rf_x", mode="range", start="2026-12-08T00:00:00Z", end=NOW_ISO)
        form = self.prom.requests[-1]["form"]
        self.assertEqual((float(form["start"][0]), float(form["end"][0])), (NOW - 86400, NOW))

    async def test_range_validation(self):
        reader = self.reader(max_range_days=90)
        for kwargs, message in (
            ({"duration": "91d"}, "at most 90 days"),
            ({"start": NOW_ISO, "end": "2026-12-08T00:00:00Z"}, "start before"),
            ({"start": NOW_ISO, "end": NOW_ISO}, "start before"),
            ({"start": "-1h", "duration": "1h"}, "not both"),
            ({"duration": "soon"}, "not a duration"),
            ({"time_value": "-1h"}, "time is for instant"),
        ):
            with self.subTest(kwargs), self.assertRaisesRegex(ToolError, message):
                await reader.query("rf_x", mode="range", **kwargs)
        with self.assertRaisesRegex(ToolError, "mode='range'"):
            await reader.query("rf_x", duration="1h")
        with self.assertRaisesRegex(ToolError, "mode must be"):
            await reader.query("rf_x", mode="sideways")
        self.assertEqual(self.prom.requests, [], "nothing invalid reaches the server")

    async def test_series_cap_and_truncation_hint(self):
        self.prom.handlers["/api/v1/query"] = lambda info: vector(
            *(({"player_name": f"p{i}"}, str(i)) for i in range(300))
        )
        result = await self.reader().query("rf_x")
        self.assertEqual(result["series_count"], DEFAULT_MAX_INSTANT_SERIES)
        self.assertEqual(result["total_series"], 300)
        self.assertTrue(result["truncated"])
        self.assertIn("sum by", result["note"])
        self.assertIn("topk", result["note"])
        result = await self.reader().query("rf_x", max_series=5)
        self.assertEqual(result["series_count"], 5)
        result = await self.reader().query("rf_x", max_series=150)
        self.assertEqual(result["series_count"], 150, "a whole town fits in one instant query")
        result = await self.reader().query("rf_x", max_series=500)
        self.assertEqual(result["series_count"], HARD_MAX_INSTANT_SERIES)
        result = await self.reader(max_instant_series=80).query("rf_x", max_series=500)
        self.assertEqual(result["series_count"], 80, "the configured instant maximum caps the argument")
        result = await self.reader(max_instant_series=5000).query("rf_x", max_series=5000)
        self.assertEqual(result["series_count"], HARD_MAX_INSTANT_SERIES)

    async def test_range_series_cap_stays_small(self):
        self.prom.handlers["/api/v1/query_range"] = lambda info: matrix(
            *(({"player_name": f"p{i}"}, [(NOW - 60, "1"), (NOW, "2")]) for i in range(120))
        )
        result = await self.reader().query("rf_x", mode="range", duration="1h")
        self.assertEqual(result["series_count"], 25)
        self.assertTrue(result["truncated"])
        result = await self.reader().query("rf_x", mode="range", duration="1h", max_series=500)
        self.assertEqual(result["series_count"], 25, "the configured maximum caps the argument")
        result = await self.reader(max_series=500).query("rf_x", mode="range", duration="1h", max_series=500)
        self.assertEqual(result["series_count"], HARD_MAX_SERIES)

    async def test_instant_default_never_below_range_cap(self):
        reader = self.reader(max_series=10)
        self.assertEqual(reader._series_limit(None, "instant"), DEFAULT_MAX_INSTANT_SERIES)
        self.assertEqual(reader._series_limit(None, "range"), 10)
        reader = self.reader(max_series=50, max_instant_series=20)
        self.assertEqual(reader.max_instant_series, 50, "instant cap is at least the range cap")

    async def test_query_tool_describes_instant_cap(self):
        tools = {t.name: t for t in make_prometheus_tools(self.reader())}
        desc = tools["prometheus_query"].parameters["properties"]["max_series"]["description"]
        self.assertIn(f"1-{HARD_MAX_INSTANT_SERIES}", desc)
        self.assertIn("Range: 1-25", desc)

    async def test_promql_errors_pass_through(self):
        self.prom.handlers["/api/v1/query"] = lambda info: (400, {
            "status": "error", "errorType": "bad_data", "error": "1:6: parse error: unexpected right parenthesis",
        })
        with self.assertRaisesRegex(ToolError, r"Query error \(bad_data\): 1:6: parse error"):
            await self.reader().query("rate(rf_x)")

    async def test_http_errors_do_not_leak_the_url(self):
        self.prom.handlers["/api/v1/query"] = lambda info: (503, f"<html>{self.prom.url} down</html>")
        with self.assertRaises(ToolError) as caught:
            await self.reader().query("rf_x")
        self.assertIn("503", str(caught.exception))
        self.assertNotIn("127.0.0.1", str(caught.exception))

        self.prom.handlers["/api/v1/query"] = lambda info: (200, b"not json")
        with self.assertRaisesRegex(ToolError, "unreadable"):
            await self.reader().query("rf_x")

    async def test_unreachable_does_not_leak_the_url(self):
        port = free_port()
        reader = PrometheusReader(f"http://127.0.0.1:{port}", timeout_seconds=1)
        with self.assertRaises(ToolError) as caught:
            await reader.query("rf_x")
        message = str(caught.exception)
        self.assertEqual(message, "Prometheus is unreachable right now.")
        self.assertNotIn(str(port), message)

    async def test_response_byte_cap(self):
        big = {"resultType": "vector", "result": [
            {"metric": {"player_name": "x" * 100, "n": str(i)}, "value": [NOW, "1"]} for i in range(200)
        ]}
        self.prom.handlers["/api/v1/query"] = lambda info: ok(big)
        with self.assertRaisesRegex(ToolError, "too large"):
            await self.reader(max_bytes=4096).query("rf_x")
        result = await self.reader().query("rf_x")
        self.assertEqual(result["total_series"], 200)

    async def test_warnings_are_passed_on(self):
        self.prom.handlers["/api/v1/query"] = lambda info: ok(
            {"resultType": "vector", "result": []}, warnings=["PromQL info: metric might not be a counter"],
        )
        result = await self.reader().query("rate(rf_x[5m])")
        self.assertEqual(result["warnings"], ["PromQL info: metric might not be a counter"])

    async def test_disallowed_queries_never_reach_the_server(self):
        with self.assertRaises(ToolError):
            await self.reader().query("windows_cpu_time_total")
        self.assertEqual(self.prom.requests, [])


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

METADATA = {
    "rf_dungeons_total": [{"type": "counter", "help": "Dungeons finished", "unit": ""}],
    "rf_raid_total": [{"type": "counter", "help": "Raids finished", "unit": ""}],
    "rf_ext_desync_seconds": [{"type": "gauge", "help": "Town desync", "unit": ""}],
    "windows_cpu_time_total": [{"type": "counter", "help": "CPU", "unit": ""}],
    "go_goroutines": [{"type": "gauge", "help": "Goroutines", "unit": ""}],
    "prometheus_build_info": [{"type": "gauge", "help": "Build", "unit": ""}],
}


class DiscoveryTests(PrometheusCase):
    async def test_lists_only_allowed_metrics_with_search(self):
        self.prom.handlers["/api/v1/metadata"] = lambda info: ok(METADATA)
        tools = {t.name: t for t in make_prometheus_tools(self.reader())}
        result = await tools["prometheus_metrics"].handler()
        self.assertEqual([m["name"] for m in result["metrics"]],
                         ["rf_dungeons_total", "rf_ext_desync_seconds", "rf_raid_total"])
        self.assertEqual(result["total"], 3)
        self.assertFalse(result["truncated"])
        self.assertNotIn("windows", json.dumps(result))
        result = await tools["prometheus_metrics"].handler(search="finished")
        self.assertEqual([m["name"] for m in result["metrics"]], ["rf_dungeons_total", "rf_raid_total"])
        result = await tools["prometheus_metrics"].handler(search="DESYNC")
        self.assertEqual(result["metrics"], [{"name": "rf_ext_desync_seconds", "type": "gauge", "help": "Town desync"}])
        result = await tools["prometheus_metrics"].handler(search="cpu")
        self.assertEqual(result["total"], 0)
        result = await tools["prometheus_metrics"].handler(limit=1)
        self.assertEqual(len(result["metrics"]), 1)
        self.assertTrue(result["truncated"])
        self.assertEqual(self.prom.paths(), ["/api/v1/metadata"], "the catalog is cached")

    async def test_falls_back_to_name_values(self):
        names = ["rf_dungeons_total", "rf_ext_total_item_count", "windows_cpu_time_total", "up"]
        self.prom.handlers["/api/v1/label/__name__/values"] = lambda info: ok(names)
        for metadata in (lambda info: ok({}), None):
            with self.subTest(metadata=metadata is not None):
                self.prom.requests.clear()
                if metadata is None:
                    __ = self.prom.handlers.pop("/api/v1/metadata", None)
                else:
                    self.prom.handlers["/api/v1/metadata"] = metadata
                result = await self.reader().list_metrics()
                self.assertEqual([m["name"] for m in result["metrics"]],
                                 ["rf_dungeons_total", "rf_ext_total_item_count"])
                self.assertEqual(self.prom.paths(), ["/api/v1/metadata", "/api/v1/label/__name__/values"])

    async def test_cache_expires(self):
        self.prom.handlers["/api/v1/metadata"] = lambda info: ok(METADATA)
        reader = self.reader(cache_seconds=300)
        await reader.list_metrics()
        self.mono[0] = 299
        await reader.list_metrics()
        self.assertEqual(len(self.prom.requests), 1)
        self.mono[0] = 301
        await reader.list_metrics()
        self.assertEqual(len(self.prom.requests), 2)

    async def test_describe_metric_hides_per_player_labels(self):
        self.prom.handlers["/api/v1/metadata"] = lambda info: ok(METADATA | {
            "rf_player_stat_experience_total": [{"type": "counter", "help": "Skill exp", "unit": ""}],
        })
        self.prom.handlers["/api/v1/series"] = lambda info: ok([
            {"__name__": "rf_player_stat_experience_total", "player_name": f"player{i}", "player_id": f"id-{i}",
             "session": f"town{i % 2}", "stat": ("mining", "health")[i % 2],
             "instance": "10.0.0.5:9100", "job": "rf"}
            for i in range(30)
        ])
        self.prom.handlers["/api/v1/label/player_name/values"] = lambda info: ok(
            [f"player{i}" for i in range(30)]
        )
        tools = {t.name: t for t in make_prometheus_tools(self.reader())}
        result = await tools["prometheus_metrics"].handler(metric="rf_player_stat_experience_total")
        self.assertEqual(result["type"], "counter")
        self.assertEqual(result["series_count"], 30)
        self.assertEqual(result["labels"], {"player_id": 30, "player_name": 30, "session": 2, "stat": 2})
        self.assertEqual(result["sample_values"], {"session": ["town0", "town1"], "stat": ["health", "mining"]})
        self.assertIn("player_name", result["note"])
        dumped = json.dumps(result)
        self.assertNotIn("player17", dumped)
        self.assertNotIn("10.0.0.5", dumped)
        series_request = self.prom.requests[-1]
        self.assertEqual(series_request["method"], "POST")
        self.assertEqual(series_request["form"]["match[]"], ["rf_player_stat_experience_total"])
        self.assertEqual(float(series_request["form"]["end"][0]) - float(series_request["form"]["start"][0]), 86400)

        result = await tools["prometheus_metrics"].handler(
            metric="rf_player_stat_experience_total", label="player_name", search="player1", limit=5,
        )
        self.assertEqual(result["values"], ["player1", "player10", "player11", "player12", "player13"])
        self.assertEqual(result["total"], 11)
        self.assertTrue(result["truncated"])
        label_request = self.prom.requests[-1]
        self.assertEqual(label_request["method"], "GET")
        self.assertEqual(label_request["query"]["match[]"], ["rf_player_stat_experience_total"])

        # Lookback is capped at 7 days.
        __ = await tools["prometheus_metrics"].handler(metric="rf_dungeons_total", lookback="30d")
        form = self.prom.requests[-1]["form"]
        self.assertEqual(float(form["end"][0]) - float(form["start"][0]), 7 * 86400)

    async def test_describe_refuses_disallowed_metrics_and_labels(self):
        self.prom.handlers["/api/v1/metadata"] = lambda info: ok(METADATA)
        tools = {t.name: t for t in make_prometheus_tools(self.reader())}
        for kwargs, message in (
            ({"metric": "windows_cpu_time_total"}, "rf_\\*, rf_ext_\\*"),
            ({"metric": "go_goroutines"}, "isn't available"),
            ({"metric": 'rf_x"}'}, "not a metric name"),
            ({"metric": "rf_dungeons_total", "label": "instance"}, "isn't available"),
            ({"metric": "rf_dungeons_total", "label": "bad-label"}, "not a label name"),
            ({"label": "session"}, "along with label"),
        ):
            with self.subTest(kwargs), self.assertRaisesRegex(ToolError, message):
                await tools["prometheus_metrics"].handler(**kwargs)
        self.assertNotIn("/api/v1/series", self.prom.paths())

    async def test_tool_names_and_schema(self):
        tools = make_prometheus_tools(self.reader())
        self.assertEqual([t.name for t in tools], ["prometheus_metrics", "prometheus_query"])
        self.assertEqual(tools[1].parameters["required"], ["query"])
        self.assertNotIn("127.0.0.1", json.dumps([t.schema() for t in tools]))


# ---------------------------------------------------------------------------
# Agent wiring
# ---------------------------------------------------------------------------


class AgentWiringTests(PrometheusCase):
    async def test_data_agent_gates_tools_and_prompt(self):
        gctx = GlobalContext()
        plain = DataAgent(None, "data", gctx)
        self.assertFalse(plain.has_prometheus)
        self.assertNotIn("prometheus_query", [t.name for t in plain.live_data_tools(CTX)])
        self.assertNotIn(PROMETHEUS_DATA_PROMPT, plain.build_initial_messages("q", CTX)[0]["content"])

        agent = DataAgent(None, "data", gctx, prometheus=self.reader())
        self.assertTrue(agent.has_prometheus)
        names = [t.name for t in agent.live_data_tools(CTX)]
        self.assertEqual(names[-2:], ["prometheus_metrics", "prometheus_query"])
        first = agent.build_initial_messages("q1", CTX)[0]["content"]
        second = agent.build_initial_messages("q2", CTX)[0]["content"]
        self.assertEqual(first, second, "the system prompt is static")
        self.assertTrue(first.endswith(PROMETHEUS_DATA_PROMPT))

    async def test_data_agent_run_pipes_results_into_compute(self):
        start = NOW - 1800
        self.prom.handlers["/api/v1/query_range"] = lambda info: matrix(
            ({"player_name": "alice"}, [(start, "1000"), (start + 900, "1500"), (NOW, "2600")]),
        )
        client = ScriptedClient([
            calls(("prometheus_query", {
                "query": 'sum by (player_name) (rate(rf_player_stat_experience_total{player_name="alice", stat!="health"}[10m])) * 3600',
                "mode": "range", "duration": "30m",
            })),
            calls(("compute", {"expression": "s = r1['series'][0]['summary']; s['avg']"})),
            text("alice averages 1,700 exp/hr."),
        ])
        agent = DataAgent(client, "data", GlobalContext(), prometheus=self.reader())
        answer = await agent.run("alice's exp per hour over the last 30 minutes", CTX)
        self.assertEqual(answer, "alice averages 1,700 exp/hr.")
        self.assertIn("prometheus_query", client.requests[0]["tools"])
        self.assertIn(PROMETHEUS_DATA_PROMPT, client.requests[0]["messages"][0]["content"])
        tool_messages = [m["content"] for m in client.requests[1]["messages"] if m.get("role") == "tool"]
        self.assertTrue(tool_messages[0].startswith("[r1] "))
        computed = client.tool_results(2)[0]
        self.assertEqual(computed["result"], "1700")

    async def test_data_agent_refused_query_returns_an_error_to_the_model(self):
        client = ScriptedClient([
            calls(("prometheus_query", {"query": "windows_cpu_time_total"})),
            text("I can't read that."),
        ])
        agent = DataAgent(client, "data", GlobalContext(), prometheus=self.reader())
        __ = await agent.run("cpu?", CTX)
        error = client.tool_results(1)[0]["error"]
        self.assertIn("rf_*", error)
        self.assertNotIn("127.0.0.1", error)
        self.assertEqual(self.prom.requests, [])

    async def test_orchestrator_prompt_section_is_gated_and_ordered(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb = KBStore(Path(tmp) / "kb")
            await kb.ensure_repo()
            client = ScriptedClient([])
            plain = Orchestrator(client, "small", kb, data_agent=DataAgent(None, "data", GlobalContext()))
            self.assertNotIn(PROMETHEUS_ORCHESTRATOR_PROMPT, await plain._system_prompt())

            agent = DataAgent(None, "data", GlobalContext(), prometheus=self.reader())
            orch = Orchestrator(client, "small", kb, data_agent=agent)
            prompt = await orch._system_prompt()
            self.assertEqual(prompt, await orch._system_prompt(), "the prompt is stable across calls")
            self.assertIn(PROMETHEUS_ORCHESTRATOR_PROMPT, prompt)
            self.assertLess(prompt.index(PROMETHEUS_ORCHESTRATOR_PROMPT), prompt.index("KB index:"))
            self.assertEqual(
                prompt.replace("\n\n" + PROMETHEUS_ORCHESTRATOR_PROMPT, ""), await plain._system_prompt(),
                "the section is the only difference",
            )

    async def test_researcher_inherits_tools_and_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            nest = base / "RavenNest"
            (nest / "src").mkdir(parents=True)
            (nest / "src" / "Sailing.cs").write_text("int Exp(int level) => level * 25;\n", encoding="utf-8")
            sandbox = SourceSandbox.from_paths(ravennest=nest)
            kb = KBStore(base / "kb")
            await kb.ensure_repo()
            job = ResearchJob(
                "job-prom", "sailing exp rate", "kb miss", None,
                [requester("alice", "1", question="how fast does sailing exp go?")], "k", 0.0,
                town="town1", personalized=True,
            )
            for with_prom in (False, True):
                with self.subTest(prometheus=with_prom):
                    agent = DataAgent(None, "data", GlobalContext(), prometheus=self.reader() if with_prom else None)
                    client = ScriptedClient([
                        calls(("src_read", {"repo": "ravennest", "path": "src/Sailing.cs"})),
                        calls(("kb_write_note", {
                            "path": "game/sailing-exp.md", "title": "Sailing Exp",
                            "summary": "Exp per sailing level.", "body": "Exp = level x 25.",
                            "sources": ["ravennest:src/Sailing.cs"], "commit_message": "kb: sailing exp",
                        })),
                        text("Sailing exp is level x 25."),
                    ])
                    researcher = CodeResearcher(client, "big", kb, sandbox, max_steps=6,
                                                transcripts_dir=str(base / "logs"), data_agent=agent)
                    __ = await researcher.run(job)
                    first = client.requests[0]
                    system = first["messages"][0]["content"]
                    if with_prom:
                        self.assertEqual(first["tools"][-2:], ["prometheus_metrics", "prometheus_query"])
                        self.assertIn(PROMETHEUS_RESEARCHER_PROMPT, system)
                        self.assertLess(system.index("Live game data (read-only tools"),
                                        system.index(PROMETHEUS_RESEARCHER_PROMPT))
                    else:
                        self.assertNotIn("prometheus_query", first["tools"])
                        self.assertNotIn(PROMETHEUS_RESEARCHER_PROMPT, system)


# ---------------------------------------------------------------------------
# Service and !aistatus
# ---------------------------------------------------------------------------


class ServiceWiringTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def service(self, **overrides: Any) -> AiHelpService:
        settings = Settings(ai_help_enabled=True, ai_help_chat_log_enabled=False, **overrides)
        return AiHelpService(settings, GlobalContext(), syncer=SourceSyncer([]))

    async def test_reader_needs_the_flag_and_a_url(self):
        self.assertIsNone(self.service().prometheus)
        self.assertIsNone(self.service(prometheus_url="http://prom:9090", ai_help_prometheus_enabled=False).prometheus)
        service = self.service(
            prometheus_url="http://prom:9090",
            ai_help_prometheus_allowed_prefixes=" rf_ , rf_ext_ ,",
            ai_help_prometheus_max_series=10,
        )
        self.assertIsNotNone(service.prometheus)
        assert service.prometheus is not None
        self.assertEqual(service.prometheus.allowed_prefixes, ("rf_", "rf_ext_"))
        self.assertEqual(service.prometheus.max_series, 10)
        self.assertTrue((await service.status())["prometheus"])
        self.assertFalse((await self.service().status())["prometheus"])

    async def test_data_agent_gets_the_reader(self):
        service = self.service(
            prometheus_url="http://prom:9090", opencode_api_key="key", ai_help_orchestrator_model="go/small",
        )
        self.assertIsNotNone(service.data_agent)
        assert service.data_agent is not None
        self.assertIs(service.data_agent.prometheus, service.prometheus)
        self.assertTrue(service.data_agent.has_prometheus)


class AiStatusTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        @asynccontextmanager
        async def session_factory():
            async with AsyncSession(self.engine) as session:
                try:
                    yield session
                    await session.commit()
                except BaseException:
                    await session.rollback()
                    raise

        self.session_factory = session_factory
        self.patch = mock.patch.object(ai_help_cog, "get_async_session", session_factory)
        self.patch.start()
        self.cogs: list[AiHelpCog] = []

    async def asyncTearDown(self):
        for cog in self.cogs:
            await cog.stop()
        self.patch.stop()
        await self.engine.dispose()
        self.tmp.cleanup()

    async def status_reply(self, **overrides: Any) -> str:
        gctx = GlobalContext()
        gctx.twitch_chat = mock.AsyncMock()
        settings = Settings(
            ai_help_enabled=True,
            opencode_api_key="key",
            ai_help_orchestrator_model="small",
            ai_help_kb_dir=str(self.base / f"kb{len(self.cogs)}"),
            ai_help_transcripts_dir=str(self.base / "logs"),
            ai_help_chat_log_enabled=False,
            **overrides,
        )
        service = AiHelpService(
            settings, gctx, channelbot_root=self.base, client=ScriptedClient([]),
            syncer=SourceSyncer([]), memory=MemoryStore(session_factory=self.session_factory),
        )
        event_manager = EventManager(gctx)
        event_manager.add_dispatcher(CommandDispatcher())
        await event_manager.add_cog(AiHelpCog, service=service)
        cog: AiHelpCog = event_manager.cogs["AiHelpCog"]
        self.cogs.append(cog)
        twitch_chat = mock.AsyncMock()
        event = TwitchMessageEvent(
            platform=EventSource.Twitch, data=mock.Mock(), text="!aistatus", id="msg-1",
            author_login="viewer", author_name="viewer", author_id="id-viewer",
            author_roles={UserRole.USER}, room_name="town1", room_id="100",
            bot_user_login="bot", bot_user_name="bot", bot_user_id="bot-id",
            bot_twitch=mock.Mock(), channel_twitch=None, twitch_chat=twitch_chat,
        )
        await event_manager.process_event(event)
        await cog.wait_idle()
        return twitch_chat.send_message.call_args_list[0].args[1]

    async def test_aistatus_shows_prometheus_without_its_url(self):
        reply = await self.status_reply(prometheus_url="http://secret-host.internal:9091")
        self.assertIn("prometheus on", reply)
        self.assertNotIn("secret-host", reply)
        self.assertNotIn("9091", reply)
        reply = await self.status_reply()
        self.assertIn("prometheus off", reply)

    async def test_help_doc_mentions_history(self):
        self.assertIn("History & trends", AiHelpCog.help_doc.fget(mock.Mock(service=None)))  # type: ignore[attr-defined]


if __name__ == "__main__":
    unittest.main()
