"""Streaming, request timers, tokens-per-second tracking and model fallback chains.

A real aiohttp server streams server-sent events with controlled timing. Timers are
shrunk to fractions of a second so the tests run quickly.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from collections.abc import Awaitable, Callable
from typing import Any
from unittest import mock

from aiohttp import web

from async_case import AsyncTestCase
from bot.ai_help import client as client_module
from bot.ai_help.client import (
    MODEL_TAG,
    ChainBreaker,
    OpenCodeClient,
    ProviderClient,
    StreamPolicy,
    _StreamAccumulator,
    model_scope,
    parse_model_chain,
    run_agent_loop,
)
from bot.ai_help.errors import AiClientError, ProviderError
from bot.ai_help.service import stream_policies
from bot.ai_help.transcript import Transcript
from bot.ai_help.types import Tool
from bot.clients.session import close_session
from bot.config import Settings

Event = tuple[float, bytes]
Behaviour = Callable[[web.Request], Awaitable[list[Event] | web.StreamResponse]]


def chunk(delta: dict[str, Any] | None = None, finish: str | None = None) -> bytes:
    body = {"choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}
    return b"data: " + json.dumps(body).encode() + b"\n\n"


def usage_chunk(prompt: int = 10, completion: int = 5) -> bytes:
    body = {"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": completion}}
    return b"data: " + json.dumps(body).encode() + b"\n\n"


DONE = b"data: [DONE]\n\n"


def answer(text: str = "hello", *, first_delay: float = 0.0, completion_tokens: int = 5) -> list[Event]:
    """A quick, complete streamed answer."""
    return [
        (first_delay, chunk({"role": "assistant"})),
        (0.0, chunk({"content": text})),
        (0.0, chunk(finish="stop")),
        (0.0, usage_chunk(completion=completion_tokens)),
        (0.0, DONE),
    ]


def trickle(pieces: int, piece: str, gap: float, *, completion_tokens: int | None = None) -> list[Event]:
    """An answer streamed `piece` by `piece`, `gap` seconds apart."""
    events: list[Event] = [(0.0, chunk({"role": "assistant"}))]
    events += [(gap if i else 0.0, chunk({"content": piece})) for i in range(pieces)]
    tokens = completion_tokens if completion_tokens is not None else round(pieces * len(piece) / 3.5)
    events += [(0.0, chunk(finish="stop")), (0.0, usage_chunk(completion=tokens)), (0.0, DONE)]
    return events


FAST_POLICY = StreamPolicy(
    first_token_s=0.3, stall_s=0.3, total_s=5.0, min_tps=40.0,
    tps_window_s=0.3, slow_grace_s=0.15, max_sunk_s=5.0, fallback_speedup=1.5,
)


class StreamServerCase(AsyncTestCase):
    """A Go and a Zen endpoint, each answering from its own script of behaviours."""

    async def asyncSetUp(self):
        self.script: dict[str, list[list[Event] | Behaviour]] = {"go": [], "zen": []}
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.sleeps: list[float] = []
        for name, value in (("MIN_TPS_SECONDS", 0.1), ("MIN_TPS_TOKENS", 5)):
            patcher = mock.patch.object(client_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        def handler(provider: str):
            async def handle(request: web.Request):
                self.requests.append((provider, await request.json()))
                if not self.script[provider]:
                    return web.json_response({"error": {"message": "script ran out"}}, status=400)
                step = self.script[provider].pop(0)
                if callable(step):
                    step = await step(request)
                    if isinstance(step, web.StreamResponse):
                        return step
                response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await response.prepare(request)
                try:
                    for delay, raw in step:
                        if delay:
                            await asyncio.sleep(delay)
                        await response.write(raw)
                except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
                    return response
                return response
            return handle

        app = web.Application()
        app.router.add_post("/go/v1/chat/completions", handler("go"))
        app.router.add_post("/zen/v1/chat/completions", handler("zen"))
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.now = 1000.0

    async def asyncTearDown(self):
        await close_session()
        await self.runner.cleanup()

    async def fake_sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def provider(self, name: str, **kwargs: Any) -> ProviderClient:
        return ProviderClient(
            "key", f"http://127.0.0.1:{self.port}/{name}/v1", "test/1", sleep=self.fake_sleep,
            name=f"OpenCode {name}", **kwargs,
        )

    def client(self, policy: StreamPolicy = FAST_POLICY, **kwargs: Any) -> OpenCodeClient:
        return OpenCodeClient(
            {"go": self.provider("go"), "zen": self.provider("zen")},
            policies={"default": policy}, clock=lambda: self.now, **kwargs,
        )

    def providers_asked(self) -> list[str]:
        return [provider for provider, _ in self.requests]


class StreamReadingTests(StreamServerCase):
    async def test_streamed_text_reasoning_tool_calls_and_usage(self):
        self.script["go"].append([
            (0.0, chunk({"role": "assistant"})),
            (0.0, chunk({"reasoning_content": "think "})),
            (0.0, chunk({"reasoning": "more"})),
            (0.0, chunk({"content": "Hel"})),
            (0.01, chunk({"content": "lo"})),
            (0.0, chunk({"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                                         "function": {"name": "echo", "arguments": "{\"x\""}}]})),
            (0.0, chunk({"tool_calls": [{"index": 1, "id": "c2", "function": {"name": "echo", "arguments": ""}}]})),
            (0.0, chunk({"tool_calls": [{"index": 0, "function": {"arguments": ": 2}"}}]})),
            (0.0, chunk({"tool_calls": [{"index": 1, "function": {"arguments": "{\"x\": 3}"}}]})),
            (0.0, chunk(finish="tool_calls")),
            (0.0, b": keep-alive\n\n"),
            (0.0, usage_chunk(prompt=40, completion=12)),
            (0.0, DONE),
        ])
        result = await self.provider("go").complete(model="glm", messages=[{"role": "user", "content": "hi"}])
        self.assertEqual(result.content, "Hello")
        self.assertEqual([(c.id, c.name, c.arguments) for c in result.tool_calls],
                         [("c1", "echo", {"x": 2}), ("c2", "echo", {"x": 3})])
        self.assertEqual(result.message["reasoning_content"], "think more")
        self.assertEqual(result.message[MODEL_TAG], "glm")
        self.assertEqual((result.usage.prompt_tokens, result.usage.completion_tokens), (40, 12))
        self.assertEqual(result.finish_reason, "tool_calls")
        self.assertIsNotNone(result.ttft_s)
        self.assertGreater(result.output_chars, 0)
        payload = self.requests[0][1]
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["stream_options"], {"include_usage": True})

    def test_accumulator_joins_split_lines_and_events(self):
        acc = _StreamAccumulator()
        acc.feed_line(b"event: message")
        acc.feed_line(b'data: {"choices": [{"delta": {"content": "a"}}]}')
        acc.feed_line(b"")
        acc.feed_line(b'data: {"choices": [{"delta": ')
        acc.feed_line(b'data: {"content": "b"}, "finish_reason": "stop"}]}')
        acc.feed_line(b"")
        self.assertEqual(acc.message()["content"], "ab")
        self.assertEqual(acc.finish_reason, "stop")

    async def test_answer_without_done_or_finish_is_a_broken_stream(self):
        self.script["go"].append([(0.0, chunk({"content": "half an ans"}))])
        with self.assertRaises(ProviderError) as caught:
            await self.provider("go").complete(model="glm", messages=[], max_retries=0)
        self.assertEqual(caught.exception.kind, "broken_stream")

    async def test_error_chunk_is_classified_like_an_http_error(self):
        self.script["go"].append([(0.0, b'data: {"error": {"message": "upstream exploded", "code": 503}}\n\n')])
        self.script["go"].append(answer("recovered"))
        result = await self.provider("go").complete(model="glm", messages=[])
        self.assertEqual(result.content, "recovered")
        self.assertEqual(len(self.sleeps), 1)

    async def test_json_reply_to_a_stream_request_still_works(self):
        async def plain(_request):
            return web.json_response({"choices": [{"message": {"content": "plain"}, "finish_reason": "stop"}]})
        self.script["go"].append(plain)
        result = await self.provider("go").complete(model="glm", messages=[])
        self.assertEqual(result.content, "plain")

    async def test_nostream_sends_no_stream_flag(self):
        async def plain(_request):
            return web.json_response({"choices": [{"message": {"content": "plain"}}]})
        self.script["go"].append(plain)
        result = await self.client().complete(model="go/glm!nostream", messages=[])
        self.assertEqual(result.content, "plain")
        self.assertNotIn("stream", self.requests[0][1])


class TimerTests(StreamServerCase):
    async def test_keep_alives_do_not_count_as_a_first_token(self):
        self.script["go"].append([(0.0, chunk({"role": "assistant"}))] + [(0.1, b": ping\n\n")] * 6)
        with self.assertRaises(ProviderError) as caught:
            await self.provider("go").complete(model="glm", messages=[], policy=FAST_POLICY, max_retries=0)
        self.assertEqual(caught.exception.kind, "first_token_timeout")

    async def test_stall_mid_stream(self):
        self.script["go"].append([(0.0, chunk({"content": "start"})), (0.6, chunk({"content": "late"}))])
        with self.assertRaises(ProviderError) as caught:
            await self.provider("go").complete(model="glm", messages=[], policy=FAST_POLICY, max_retries=0)
        self.assertEqual(caught.exception.kind, "stall")

    async def test_total_limit(self):
        self.script["go"].append(trickle(20, "word ", 0.05))
        policy = StreamPolicy(first_token_s=0.3, stall_s=0.3, total_s=0.4, min_tps=0)
        with self.assertRaises(ProviderError) as caught:
            await self.provider("go").complete(model="glm", messages=[], policy=policy, max_retries=0)
        self.assertEqual(caught.exception.kind, "total_timeout")

    async def test_single_model_retries_a_slow_first_token_in_place(self):
        self.script["go"].append(answer(first_delay=0.6))
        self.script["go"].append(answer("second try"))
        result = await self.client().complete(model="go/glm", messages=[])
        self.assertEqual((result.content, result.model), ("second try", "go/glm"))
        self.assertEqual(self.providers_asked(), ["go", "go"])


class FallbackTests(StreamServerCase):
    async def test_slow_first_token_falls_back_and_is_logged(self):
        self.script["go"].append(answer(first_delay=0.6))
        self.script["zen"].append(answer("from zen"))
        transcript = Transcript(None, "ask")
        client = self.client()
        with model_scope("orchestrator", transcript=transcript):
            result = await client.complete(model="go/glm#low, zen/kimi", messages=[])
        self.assertEqual((result.content, result.model), ("from zen", "zen/kimi"))
        [event] = [e for e in transcript.events if e["kind"] == "model_fallback"]
        self.assertEqual((event["from"], event["to"], event["reason"]), ("go/glm#low", "zen/kimi", "first_token_timeout"))
        self.assertGreater(client.health("go/glm").degraded_for(self.now), 0)

    async def test_server_error_falls_back_without_retrying_in_place(self):
        async def broken(_request):
            return web.json_response({"error": {"message": "bad gateway"}}, status=502)
        self.script["go"].append(broken)
        self.script["zen"].append(answer("from zen"))
        result = await self.client().complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(result.model, "zen/kimi")
        self.assertEqual(self.providers_asked(), ["go", "zen"])
        self.assertEqual(self.sleeps, [])

    async def test_never_uses_a_model_outside_the_chain(self):
        async def broken(_request):
            return web.json_response({"error": {"message": "down"}}, status=500)
        self.script["go"] = [broken] * 5
        with self.assertRaises(AiClientError):
            await self.client().complete(model="go/glm", messages=[])
        self.assertEqual(set(self.providers_asked()), {"go"})

    async def test_last_model_failing_raises_its_error(self):
        async def broken(_request):
            return web.json_response({"error": {"message": "down"}}, status=500)
        self.script["go"].append(broken)
        self.script["zen"] = [broken] * 5
        with self.assertRaises(ProviderError) as caught:
            await self.client().complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(caught.exception.kind, "http_5xx")

    async def test_degraded_model_is_skipped_then_probed(self):
        client = self.client()
        self.script["go"].append(answer(first_delay=0.6))
        self.script["zen"] += [answer("z1"), answer("z2")]
        await client.complete(model="go/glm, zen/kimi", messages=[])
        await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(self.providers_asked(), ["go", "zen", "zen"])
        self.now += 181
        self.script["go"].append(answer("back"))
        result = await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(result.model, "go/glm")
        self.assertEqual(client.health("go/glm").streak, 0)

    async def test_failed_probe_doubles_the_wait(self):
        client = self.client()
        self.script["go"] += [answer(first_delay=0.6), answer(first_delay=0.6)]
        self.script["zen"] += [answer(), answer()]
        await client.complete(model="go/glm, zen/kimi", messages=[])
        self.now += 181
        await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(self.providers_asked(), ["go", "zen", "go", "zen"])
        self.assertGreater(client.health("go/glm").degraded_for(self.now), 300)

    async def test_every_model_degraded_still_tries_the_one_that_recovers_first(self):
        client = self.client()
        client.health("go/glm").record_failure(self.now, "stall")
        client.health("zen/kimi").record_failure(self.now - 100, "stall")
        self.script["zen"].append(answer("z"))
        result = await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(result.model, "zen/kimi")

    async def test_a_scope_stays_on_its_fallback(self):
        client = self.client()
        self.script["go"] += [answer(first_delay=0.6), answer("go again")]
        self.script["zen"] += [answer("z1"), answer("z2")]
        choices: dict[str, int] = {}
        with model_scope("orchestrator", choices=choices):
            await client.complete(model="go/glm, zen/kimi", messages=[])
            self.now += 1000
            second = await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(second.model, "zen/kimi")
        third = await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(third.model, "go/glm")
        self.assertEqual(choices, {"go/glm, zen/kimi": 1})

    async def test_too_big_for_a_model_skips_it(self):
        self.script["zen"].append(answer("big"))
        messages = [{"role": "user", "content": "x" * 4000}]
        result = await self.client().complete(model="go/small@100, zen/kimi", messages=messages)
        self.assertEqual(result.model, "zen/kimi")
        self.assertEqual(self.providers_asked(), ["zen"])

    async def test_reasoning_of_another_model_is_not_sent(self):
        self.script["zen"].append(answer())
        self.script["go"].append(answer())
        messages = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a", "reasoning_content": "glm thoughts", MODEL_TAG: "glm"},
            {"role": "user", "content": "q2"},
        ]
        client = self.client()
        await client.complete(model="zen/kimi", messages=messages)
        await client.complete(model="go/glm", messages=messages)
        to_kimi, to_glm = self.requests[0][1]["messages"][1], self.requests[1][1]["messages"][1]
        self.assertEqual(to_kimi, {"role": "assistant", "content": "a"})
        self.assertEqual(to_glm, {"role": "assistant", "content": "a", "reasoning_content": "glm thoughts"})
        self.assertIn(MODEL_TAG, messages[1], "the caller's history keeps its tag")

    async def test_chain_breaker_is_open_only_while_every_provider_is(self):
        client = self.client()
        breaker = client.breaker_for("go/glm, zen/kimi")
        self.assertIsInstance(breaker, ChainBreaker)
        client.providers["go"].breaker.trip(100)
        self.assertEqual(breaker.retry_after(), 0)
        client.providers["zen"].breaker.trip(50)
        self.assertGreater(breaker.retry_after(), 40)
        self.assertIs(client.breaker_for("go/a, go/b"), client.providers["go"].breaker)

    async def test_quota_on_the_first_model_falls_back(self):
        async def quota(_request):
            return web.json_response({"error": {"type": "provider.limit", "message": "Weekly usage limit"}}, status=429)
        self.script["go"].append(quota)
        self.script["zen"].append(answer("z"))
        client = self.client()
        result = await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(result.model, "zen/kimi")
        self.script["zen"].append(answer("z again"))
        await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(self.providers_asked(), ["go", "zen", "zen"], "go's breaker is open")


class TpsTests(StreamServerCase):
    # 7 characters every 0.05 s is 2 tokens per 0.05 s at 3.5 characters a token: 40 tokens/s.
    # Slow streams send 3 characters (about 17 tokens/s), fast ones 70 (400 tokens/s).

    async def test_slow_stream_is_cut_off_for_a_faster_fallback(self):
        self.script["go"].append(trickle(60, "abc", 0.05))
        self.script["zen"].append(answer("fast"))
        transcript = Transcript(None, "ask")
        client = self.client()
        with model_scope("data", transcript=transcript):
            result = await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(result.model, "zen/kimi")
        [event] = [e for e in transcript.events if e["kind"] == "model_fallback"]
        self.assertEqual(event["reason"], "slow_tps")
        self.assertLess(event["tps"], 40)
        self.assertGreater(event["wasted_tokens"], 0)
        self.assertLess(event["waited_s"], 2.0, "cut off long before the 3 s stream ended")
        self.assertEqual(client.health("go/glm").cutoffs, 1)

    async def test_short_pause_in_a_fast_stream_is_not_cut(self):
        events = trickle(10, "x" * 70, 0.02)
        events.insert(6, (0.12, b": pause\n\n"))
        self.script["go"].append(events)
        result = await self.client().complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(result.model, "go/glm")
        self.assertEqual(self.providers_asked(), ["go"])

    async def test_not_cut_when_the_fallback_is_not_much_faster(self):
        client = self.client()
        client.health("zen/kimi").avg_tps = 20.0
        self.script["go"].append(trickle(16, "abc", 0.05))
        result = await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(result.model, "go/glm")

    async def test_not_cut_when_the_fallback_is_degraded(self):
        client = self.client()
        client.health("zen/kimi").record_failure(self.now - 1000, "stall")
        client.health("zen/kimi").record_failure(self.now, "stall")
        client.health("go/glm").avg_tps = 100.0
        self.script["go"].append(trickle(16, "abc", 0.05))
        result = await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(result.model, "go/glm")

    async def test_not_cut_after_the_sunk_time(self):
        policy = StreamPolicy(
            first_token_s=0.3, stall_s=0.3, total_s=5.0, min_tps=40.0, tps_window_s=0.3, slow_grace_s=0.15,
            max_sunk_s=0.2,
        )
        self.script["go"].append(trickle(16, "abc", 0.05))
        transcript = Transcript(None, "ask")
        client = self.client(policy)
        with model_scope("data", transcript=transcript):
            result = await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(result.model, "go/glm")
        self.assertLess(result.tps, 40)
        self.assertEqual([e["kind"] for e in transcript.events if e["kind"] == "slow_provider"], ["slow_provider"])
        self.script["zen"].append(answer())
        await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(self.providers_asked(), ["go", "zen"], "a model averaging below the minimum is skipped")

    async def test_single_model_is_never_cut(self):
        self.script["go"].append(trickle(16, "abc", 0.05))
        result = await self.client().complete(model="go/glm", messages=[])
        self.assertEqual(result.model, "go/glm")
        self.assertLess(result.tps, 40)

    async def test_min_tps_zero_turns_the_check_off(self):
        self.script["go"].append(trickle(16, "abc", 0.05))
        client = self.client(StreamPolicy(first_token_s=0.3, stall_s=0.3, min_tps=0, tps_window_s=0.3, slow_grace_s=0.1))
        result = await client.complete(model="go/glm, zen/kimi", messages=[])
        self.assertEqual(result.model, "go/glm")
        self.assertEqual(client.health("go/glm").degraded_for(self.now), 0)

    async def test_chars_per_token_follows_the_real_usage(self):
        client = self.client(StreamPolicy(min_tps=0))
        self.script["go"].append(trickle(10, "x" * 70, 0.02, completion_tokens=100))
        await client.complete(model="go/glm", messages=[])
        self.assertGreater(client.health("go/glm").chars_per_token, 3.5)

    async def test_llm_usage_records_the_model_that_answered_and_its_speed(self):
        self.script["go"].append(answer(first_delay=0.6))
        self.script["zen"].append(trickle(10, "x" * 70, 0.02))
        transcript = Transcript(None, "ask")
        answer_text = await run_agent_loop(
            self.client(), model="go/glm, zen/kimi", messages=[{"role": "user", "content": "q"}],
            tools=[Tool("noop", "", {"type": "object", "properties": {}}, lambda: None)],
            max_steps=2, transcript=transcript, agent="orchestrator",
        )
        self.assertTrue(answer_text.startswith("xxx"))
        [usage] = [e for e in transcript.events if e["kind"] == "llm_usage"]
        self.assertEqual(usage["model"], "zen/kimi")
        self.assertIn("ttft_s", usage)
        self.assertIn("tps", usage)
        self.assertEqual(len([e for e in transcript.events if e["kind"] == "model_fallback"]), 1)

    def test_health_report_flags_slow_models(self):
        client = OpenCodeClient({}, policies={"default": StreamPolicy(min_tps=40)}, clock=lambda: self.now)
        client.health("go/glm").avg_tps = 31.0
        client.health("zen/kimi").avg_tps = 80.0
        report = client.health_report()
        self.assertTrue(report["go/glm"]["slow"])
        self.assertFalse(report["zen/kimi"]["slow"])


class ChainParsingTests(unittest.TestCase):
    def test_entries_and_options(self):
        chain = parse_model_chain(" go/glm-5.1#low@200000 , zen/kimi-k2.5!nostream ")
        self.assertEqual([(e.spec, e.provider, e.model, e.name, e.context_limit, e.stream) for e in chain], [
            ("go/glm-5.1#low", "go", "glm-5.1#low", "glm-5.1", 200000, True),
            ("zen/kimi-k2.5", "zen", "kimi-k2.5", "kimi-k2.5", None, False),
        ])
        self.assertEqual(chain[0].key, "go/glm-5.1")

    def test_bad_chains_are_refused(self):
        for value in ("go/a,", "go/a, go/a", "go/a, kimi", "go/a@0", "go/a@12#low", "go/a!x"):
            with self.assertRaises(ValueError, msg=value):
                parse_model_chain(value)

    def test_check_model_checks_every_entry(self):
        client = OpenCodeClient({"go": ProviderClient("k", "http://x/v1", "t")})
        self.assertIsNone(client.check_model("go/a, go/b"))
        self.assertIn("isn't set up", client.check_model("go/a, zen/b"))


class SettingsTests(unittest.TestCase):
    def test_forty_tps_is_slow_for_every_agent_by_default(self):
        policies = stream_policies(Settings.from_env({}))
        for agent in ("default", "orchestrator", "data", "router", "researcher", "invalidator"):
            self.assertEqual(policies[agent].min_tps, 40.0, agent)
        self.assertEqual(policies["researcher"].first_token_s, 60.0)
        self.assertEqual(policies["orchestrator"].first_token_s, 20.0)

    def test_per_agent_overrides(self):
        settings = Settings.from_env({
            "AI_HELP_MIN_TPS": "30", "AI_HELP_RESEARCHER_MIN_TPS": "0", "AI_HELP_STREAMING": "false",
            "AI_HELP_STREAM_STALL_SECONDS": "15",
        })
        policies = stream_policies(settings)
        self.assertEqual((policies["data"].min_tps, policies["researcher"].min_tps), (30.0, 0.0))
        self.assertEqual(policies["data"].stall_s, 15.0)
        self.assertFalse(settings.ai_help_streaming)

    def test_audit_uses_the_researcher_policy(self):
        client = OpenCodeClient({}, policies=stream_policies(Settings.from_env({})))
        self.assertEqual(client.policy_for("audit").first_token_s, 60.0)
        self.assertEqual(client.policy_for(None).first_token_s, 20.0)


if __name__ == "__main__":
    unittest.main()
