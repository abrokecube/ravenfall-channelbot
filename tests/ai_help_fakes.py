"""Shared fakes for the AI help tests: a scripted OpenCode Go client and git helpers."""

from __future__ import annotations

import copy
import inspect
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from bot.ai_help.client import CircuitBreaker
from bot.ai_help.types import Completion, ToolCall, Usage

GIT_ID = ("-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false")


def text(content: str) -> Completion:
    """A plain answer."""
    return Completion(content, (), {"role": "assistant", "content": content}, Usage(10, 5, 2), "stop")


def calls(*specs: tuple[str, dict[str, Any]]) -> Completion:
    """A turn that calls tools: `calls(("kb_read", {"paths": [...]}))`."""
    tool_calls = tuple(ToolCall(f"call_{i}", name, args, json.dumps(args)) for i, (name, args) in enumerate(specs))
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.raw_arguments}}
            for c in tool_calls
        ],
    }
    return Completion("", tool_calls, message, Usage(10, 5, 0), "tool_calls")


class ScriptedClient:
    """Stands in for OpenCodeGoClient: returns scripted completions in order.

    A script step may be a Completion, an exception to raise, or a callable taking the
    messages so far and returning either. Pass a dict of {model: steps} to script
    agents that run at the same time separately.
    """

    def __init__(self, script: list[Any] | dict[str, list[Any]]):
        self.script = {k: list(v) for k, v in script.items()} if isinstance(script, dict) else list(script)
        self.requests: list[dict[str, Any]] = []
        self.breaker = CircuitBreaker()

    async def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools=None,
        tool_choice=None,
        session_id=None,
        request_timeout=None,
        max_retries=None,
        on_retry=None,
    ):
        self.requests.append({
            "model": model,
            "messages": copy.deepcopy(messages),
            "tools": [t.name for t in tools] if tools else [],
            "tool_choice": tool_choice,
            "session_id": session_id,
            "max_retries": max_retries,
        })
        steps = self.script[model] if isinstance(self.script, dict) else self.script
        if not steps:
            raise AssertionError(f"ScriptedClient ran out of steps for {model}")
        step = steps.pop(0)
        if callable(step) and not isinstance(step, Completion):
            step = step(messages)
            if inspect.isawaitable(step):
                step = await step
        if isinstance(step, BaseException):
            raise step
        return step

    def tool_results(self, request_index: int) -> list[dict[str, Any]]:
        """The tool results of the latest turn in one request, parsed from JSON where possible (a leading `[rN] ` name tag is dropped)."""
        out = []
        messages = self.requests[request_index]["messages"]
        start = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=len(messages))
        for m in messages[start + 1:]:
            if m.get("role") == "tool":
                try:
                    out.append(json.loads(re.sub(r"^\[r\d+\] ", "", m["content"])))
                except (json.JSONDecodeError, TypeError):
                    out.append(m["content"])
        return out


def git(cwd: str | Path, *args: str, env: dict[str, str] | None = None) -> str:
    """Runs git with a test identity and returns stdout."""
    full_env = {**os.environ, **(env or {})}
    result = subprocess.run(["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True, env=full_env)
    if result.returncode != 0:
        raise RuntimeError(f"git {args}: {result.stderr}")
    return result.stdout.strip()


def make_repo(path: Path, files: dict[str, str], message: str = "init", date: str | None = None) -> str:
    """Creates a git repo with files and one commit. Returns the sha."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    return commit(path, files, message, date)


def commit(path: Path, files: dict[str, str], message: str, date: str | None = None) -> str:
    """Writes files and commits them. Returns the sha."""
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    git(path, "add", "-A")
    env = {"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date} if date else None
    git(path, "commit", "-q", "-m", message, env=env)
    return git(path, "rev-parse", "HEAD")

