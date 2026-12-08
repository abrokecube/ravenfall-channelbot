"""Compare time to first token and output speed of the OpenCode Go (or Zen) models.

Streams the same prompt to each chat model a few times and prints a table of
medians: time to first token (reasoning or text), time to first answer text,
output tokens per second after the first token, and total time.

Each model is called through the API its `/models` entry recommends
(chat completions, responses, Anthropic messages, or Gemini generate-content),
at that entry's base URL. `--api chat` instead sends everything to
`<base url>/chat/completions`, the way `bot/ai_help/client.py` does.

Usage, from the repo root:

    python -m scripts.opencode_bench
    python -m scripts.opencode_bench -m glm-5.3 -m "deepseek-v4-pro#high" -n 5
    python -m scripts.opencode_bench --filter flash --concurrency 4 --csv out.csv
    python -m scripts.opencode_bench --provider zen -m kimi-k2.5

Models in BLACKLIST are left out unless named with `-m`.
`model#effort` sets a reasoning effort, as in AI_HELP_*_MODEL. Needs
OPENCODE_API_KEY in the environment or `.env` (or `--key`).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import statistics
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import aiohttp
from dotenv import load_dotenv

from bot.ai_help.client import PROVIDER_BASE_URLS, PROVIDERS

def strip_provider(specs: list[str] | None, provider: str, parser: argparse.ArgumentParser) -> list[str] | None:
    """Drop a `go/` or `zen/` prefix from `-m` specs; one for another provider is an error."""
    if not specs:
        return specs
    out = []
    for spec in specs:
        head, sep, rest = spec.partition("/")
        if sep and head in PROVIDERS:
            if head != provider:
                parser.error(f"{spec} is a {head} model; pass --provider {head}")
            spec = rest
        out.append(spec)
    return out
DEFAULT_PROMPT = (
    "Write a roughly 300 word story about a blacksmith who forges a sword for a dragon. "
    "Plain prose, no title."
)
SUPPORTED_APIS = ("chat-completions", "responses", "messages", "generate-content")
# Never benchmarked unless named with -m.
BLACKLIST = frozenset({
    "kimi-k3",
    "kimi-k3.1-pro",
    "gemini-4-argon",
    "qwen3.8-max",
    "qwen4-max",
    "grok-4.7",
    "glm-5.4",
    "step-5",
    "minimax-m4",
    "deepseek-v4-pro",
})


@dataclass
class Target:
    model: str
    effort: str | None
    api: str
    base_url: str

    @property
    def label(self) -> str:
        return f"{self.model}#{self.effort}" if self.effort else self.model


@dataclass
class Run:
    ttft: float | None = None          # first token of any kind (reasoning or text)
    ttft_text: float | None = None     # first answer text token
    total: float = 0.0
    output_tokens: int = 0
    estimated: bool = False            # token count guessed from characters
    error: str | None = None

    @property
    def tok_s(self) -> float | None:
        if self.ttft is None or self.output_tokens <= 1:
            return None
        gen = self.total - self.ttft
        return self.output_tokens / gen if gen > 0 else None


@dataclass
class Result:
    target: Target
    runs: list[Run] = field(default_factory=list)


# --- streaming --------------------------------------------------------------

async def sse_events(response: aiohttp.ClientResponse) -> AsyncIterator[dict[str, Any]]:
    """Yield each JSON `data:` payload of a server-sent event stream."""
    buffer = b""
    async for chunk in response.content.iter_any():
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if not data or data == b"[DONE]":
                continue
            try:
                yield json.loads(data)
            except ValueError:
                continue


def build_request(t: Target, prompt: str, max_tokens: int, key: str) -> tuple[str, dict, dict]:
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "User-Agent": os.getenv("AI_HELP_USER_AGENT") or "opencode-bench/1.0",
        # Required for routing; a new one per run keeps prompt caching from skewing ttft.
        "x-opencode-session": f"bench-{uuid.uuid4().hex}",
    }
    if t.api == "chat-completions":
        body: dict[str, Any] = {
            "model": t.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if t.effort:
            body["reasoning_effort"] = t.effort
        return f"{t.base_url}/chat/completions", headers, body
    if t.api == "responses":
        body = {"model": t.model, "input": prompt, "max_output_tokens": max_tokens, "stream": True}
        if t.effort:
            body["reasoning"] = {"effort": t.effort}
        return f"{t.base_url}/responses", headers, body
    if t.api == "messages":
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
        body = {
            "model": t.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "stream": True,
        }
        if t.effort:
            body["output_config"] = {"effort": t.effort}
        return f"{t.base_url}/messages", headers, body
    if t.api == "generate-content":
        headers["x-goog-api-key"] = key
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": max_tokens},
        }
        if t.effort:
            body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": t.effort}
        return f"{t.base_url}/models/{t.model}:streamGenerateContent?alt=sse", headers, body
    raise ValueError(f"unsupported api {t.api}")


def classify(api: str, ev: dict[str, Any]) -> tuple[str, str, int | None]:
    """Return (text_delta, reasoning_delta, output_tokens_if_reported) for one event."""
    text = reasoning = ""
    tokens: int | None = None
    if api == "chat-completions":
        for choice in ev.get("choices") or []:
            delta = choice.get("delta") or {}
            text += delta.get("content") or ""
            reasoning += delta.get("reasoning_content") or delta.get("reasoning") or ""
        usage = ev.get("usage") or {}
        if usage.get("completion_tokens"):
            tokens = int(usage["completion_tokens"])
    elif api == "responses":
        kind = ev.get("type", "")
        if kind == "response.output_text.delta":
            text = ev.get("delta") or ""
        elif "reasoning" in kind and kind.endswith(".delta"):
            reasoning = ev.get("delta") or ""
        elif kind in ("response.completed", "response.incomplete"):
            usage = (ev.get("response") or {}).get("usage") or {}
            if usage.get("output_tokens"):
                tokens = int(usage["output_tokens"])
    elif api == "messages":
        kind = ev.get("type", "")
        if kind == "content_block_delta":
            delta = ev.get("delta") or {}
            text = delta.get("text") or ""
            reasoning = delta.get("thinking") or ""
        elif kind == "message_delta":
            usage = ev.get("usage") or {}
            if usage.get("output_tokens"):
                tokens = int(usage["output_tokens"])
    elif api == "generate-content":
        for cand in ev.get("candidates") or []:
            for part in (cand.get("content") or {}).get("parts") or []:
                if part.get("thought"):
                    reasoning += part.get("text") or ""
                else:
                    text += part.get("text") or ""
        meta = ev.get("usageMetadata") or {}
        count = int(meta.get("candidatesTokenCount") or 0) + int(meta.get("thoughtsTokenCount") or 0)
        if count:
            tokens = count
    return text, reasoning, tokens


async def run_once(
    session: aiohttp.ClientSession, t: Target, prompt: str, max_tokens: int, key: str, timeout: float,
) -> Run:
    url, headers, body = build_request(t, prompt, max_tokens, key)
    run = Run()
    chars = 0
    start = time.perf_counter()
    try:
        async with session.post(
            url, json=body, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            if response.status != 200:
                detail = (await response.text())[:200].replace("\n", " ")
                run.error = f"HTTP {response.status}: {detail}"
                return run
            async for ev in sse_events(response):
                if ev.get("type") == "error" or (ev.get("error") and not ev.get("choices")):
                    run.error = f"stream error: {json.dumps(ev.get('error') or ev)[:200]}"
                    break
                text, reasoning, tokens = classify(t.api, ev)
                now = time.perf_counter() - start
                if (text or reasoning) and run.ttft is None:
                    run.ttft = now
                if text and run.ttft_text is None:
                    run.ttft_text = now
                chars += len(text) + len(reasoning)
                if tokens:
                    run.output_tokens = tokens
    except asyncio.TimeoutError:
        run.error = f"timed out after {timeout:.0f}s"
    except aiohttp.ClientError as e:
        run.error = f"{type(e).__name__}: {e}"
    run.total = time.perf_counter() - start
    if not run.output_tokens and chars:
        run.output_tokens = round(chars / 4)
        run.estimated = True
    if run.ttft is None and not run.error:
        run.error = "no tokens streamed"
    return run


# --- models -----------------------------------------------------------------

async def fetch_models(session: aiohttp.ClientSession, base_url: str) -> list[dict[str, Any]]:
    # The list is public; a key that /models rejects still gets a clearer error per model.
    async with session.get(f"{base_url}/models") as r:
        r.raise_for_status()
        return (await r.json()).get("data") or []


def pick_api(entry: dict[str, Any]) -> tuple[str, str] | None:
    """Choose (api, base_url) for a model entry, preferring its recommended API."""
    apis = entry.get("api") or {}
    order = [entry.get("recommended_api"), *SUPPORTED_APIS]
    for name in order:
        if name in SUPPORTED_APIS and name in apis and apis[name].get("base_url"):
            return name, apis[name]["base_url"].rstrip("/")
    # Gemini's "interactions" entry also lists generate-content; nothing else we can call.
    return None


def build_targets(args: argparse.Namespace, entries: list[dict[str, Any]]) -> tuple[list[Target], list[str]]:
    by_id = {e["id"]: e for e in entries}
    specs = args.model or [
        e["id"] for e in entries if e.get("type", "chat") == "chat" and e["id"] not in BLACKLIST
    ]
    if args.filter:
        specs = [s for s in specs if any(f.lower() in s.lower() for f in args.filter)]
    targets, skipped = [], []
    for spec in specs:
        name, _, effort = spec.partition("#")
        name, effort = name.strip(), (effort.strip() or None)
        if args.api == "chat":
            targets.append(Target(name, effort, "chat-completions", args.base_url))
            continue
        entry = by_id.get(name)
        if entry is None:
            # Unknown to /models: try plain chat completions on the main endpoint.
            targets.append(Target(name, effort, "chat-completions", args.base_url))
            continue
        picked = pick_api(entry)
        if picked is None:
            skipped.append(f"{name} (api: {', '.join(entry.get('api') or {}) or 'none'})")
            continue
        targets.append(Target(name, effort, *picked))
    return targets, skipped


# --- output -----------------------------------------------------------------

def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def fmt(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def summarize(result: Result) -> dict[str, Any]:
    ok = [r for r in result.runs if not r.error]
    return {
        "model": result.target.label,
        "api": result.target.api,
        "ok": len(ok),
        "runs": len(result.runs),
        "ttft_s": median([r.ttft for r in ok if r.ttft is not None]),
        "ttft_text_s": median([r.ttft_text for r in ok if r.ttft_text is not None]),
        "tok_s": median([v for r in ok if (v := r.tok_s) is not None]),
        "out_tokens": median([float(r.output_tokens) for r in ok]),
        "total_s": median([r.total for r in ok]),
        "estimated": any(r.estimated for r in ok),
        "error": next((r.error for r in result.runs if r.error), ""),
    }


def print_table(rows: list[dict[str, Any]]) -> None:
    headers = ["model", "api", "ok", "ttft s", "text s", "tok/s", "out tok", "total s"]
    lines = []
    for r in rows:
        lines.append([
            r["model"], r["api"], f"{r['ok']}/{r['runs']}",
            fmt(r["ttft_s"]), fmt(r["ttft_text_s"]), fmt(r["tok_s"], 1),
            fmt(r["out_tokens"], 0) + ("~" if r["estimated"] else ""), fmt(r["total_s"]),
        ])
    widths = [max(len(h), *(len(line[i]) for line in lines)) for i, h in enumerate(headers)]
    print()
    print("  ".join(h.ljust(w) if i < 2 else h.rjust(w) for i, (h, w) in enumerate(zip(headers, widths))))
    print("  ".join("-" * w for w in widths))
    for line in lines:
        print("  ".join(c.ljust(w) if i < 2 else c.rjust(w) for i, (c, w) in enumerate(zip(line, widths))))
    print("\nMedians over successful runs. ttft = first token of any kind (reasoning included),")
    print("text = first answer token, tok/s = output tokens / (total - ttft). ~ = estimated from characters.")
    failed = [r for r in rows if r["error"]]
    if failed:
        print("\nErrors:")
        for r in failed:
            print(f"  {r['model']}: {r['error']}")


# --- main -------------------------------------------------------------------

async def bench_target(
    session: aiohttp.ClientSession, t: Target, args: argparse.Namespace, key: str, sem: asyncio.Semaphore,
) -> Result:
    result = Result(t)
    async with sem:
        if args.warmup:
            await run_once(session, t, args.prompt, args.max_tokens, key, args.timeout)
        for i in range(args.runs):
            run = await run_once(session, t, args.prompt, args.max_tokens, key, args.timeout)
            result.runs.append(run)
            status = run.error or (
                f"ttft {fmt(run.ttft)}s  tok/s {fmt(run.tok_s, 1)}  tokens {run.output_tokens}"
            )
            print(f"[{t.label}] run {i + 1}/{args.runs}: {status}", flush=True)
            if run.error and run.error.startswith("HTTP 4"):
                break  # the model refuses; don't burn more requests on it
    return result


async def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-m", "--model", action="append", help="model (or model#effort); repeat. Default: all chat models")
    parser.add_argument("-f", "--filter", action="append", help="only models whose id contains this; repeat")
    parser.add_argument("-n", "--runs", type=int, default=3, help="measured runs per model (default 3)")
    parser.add_argument("--warmup", action="store_true", help="send one unmeasured request per model first")
    parser.add_argument("--concurrency", type=int, default=1, help="models benchmarked at once (default 1)")
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--timeout", type=float, default=180.0, help="seconds per request")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--api", choices=("auto", "chat"), default="auto",
                        help="auto: each model's recommended API; chat: chat completions on the base URL")
    parser.add_argument("--provider", choices=PROVIDERS, default="go",
                        help="OpenCode provider to benchmark (default go); -m may also use its go/ or zen/ prefix")
    parser.add_argument("--base-url", help="default: OPENCODE_<PROVIDER>_BASE_URL or the provider's endpoint")
    parser.add_argument("--key", default=os.getenv("OPENCODE_API_KEY") or os.getenv("OPENCODE_GO_API_KEY", ""))
    parser.add_argument("--sort", choices=("ttft", "tok_s", "total", "model"), default="tok_s")
    parser.add_argument("--csv", help="also write the summary to this CSV file")
    args = parser.parse_args()
    args.base_url = (
        args.base_url or os.getenv(f"OPENCODE_{args.provider.upper()}_BASE_URL") or PROVIDER_BASE_URLS[args.provider]
    ).rstrip("/")
    args.model = strip_provider(args.model, args.provider, parser)
    if not args.key:
        parser.error("set OPENCODE_API_KEY (environment or .env) or pass --key")

    async with aiohttp.ClientSession() as session:
        try:
            entries = await fetch_models(session, args.base_url)
        except aiohttp.ClientError as e:
            if args.api != "chat" and not args.model:
                raise SystemExit(f"couldn't list models: {e}")
            entries = []
        targets, skipped = build_targets(args, entries)
        if skipped:
            print("Skipping (no streaming API this script speaks):", ", ".join(skipped))
        if not targets:
            raise SystemExit("no models to benchmark")
        print(f"Benchmarking {len(targets)} model(s), {args.runs} run(s) each, max {args.max_tokens} tokens\n")
        sem = asyncio.Semaphore(max(1, args.concurrency))
        results = await asyncio.gather(*(bench_target(session, t, args, args.key, sem) for t in targets))

    rows = [summarize(r) for r in results]
    inf = float("inf")
    sort_keys = {
        "ttft": lambda r: r["ttft_s"] if r["ttft_s"] is not None else inf,
        "tok_s": lambda r: -(r["tok_s"] or 0),
        "total": lambda r: r["total_s"] if r["total_s"] is not None else inf,
        "model": lambda r: r["model"],
    }
    rows.sort(key=sort_keys[args.sort])
    print_table(rows)
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        print(f"\nWrote {args.csv}")


if __name__ == "__main__":
    asyncio.run(main())
