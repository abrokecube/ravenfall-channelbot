"""Flags KB notes as stale after a source repo moves, without re-researching them.

1. Deterministic: every note whose `sources` cite a file changed between the old
   and new commit (`git diff --name-only`) is flagged. No tokens.
2. A small model reads `git log --stat`, the KB index and what's already flagged,
   and may flag more notes through `mark_notes_stale` (indirect impacts).
3. All flags land in one commit: `kb(stale): flag N notes after <repo> <old>..<new>`.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from bot.ai_help.client import AiClientError, OpenCodeClient, ToolError, run_agent_loop
from bot.ai_help.compaction import DEFAULT_CONTEXT_LIMIT_TOKENS, INVALIDATOR_COMPACTION_PROMPT, ContextTracker
from bot.ai_help.kb import KBStore
from bot.ai_help.sync import SourceSyncer, SyncResult
from bot.ai_help.transcript import CURRENT_TRANSCRIPT, Transcript
from bot.ai_help.types import Tool, make_time_tool

logger = logging.getLogger(__name__)

MAX_LOG_CHARS = 12_000
MAX_STEPS = 3
INVALIDATOR_CACHE_KEY = "ai-help-invalidator"

SYSTEM_PROMPT = """You keep a Ravenfall knowledge base honest. A source repository just changed.
Read the commit log and changed files, compare them with the KB index, and call
mark_notes_stale for notes whose facts may now be wrong (e.g. a formula, drop table,
command name or mechanic they describe was touched, even through a helper file).
Do not flag notes that are clearly unrelated, and don't re-flag notes already listed as flagged.
If nothing else is affected, reply "none" without calling the tool."""


@dataclass
class InvalidationResult:
    """What one invalidation pass flagged."""

    repo: str
    deterministic: list[str] = field(default_factory=list)
    agent: list[str] = field(default_factory=list)
    flagged: list[str] = field(default_factory=list)
    commit_sha: str | None = None
    error: str | None = None


def _source_matches(source: str, repo: str, changed: set[str]) -> bool:
    if ":" not in source:
        return False
    src_repo, path = source.split(":", 1)
    return src_repo.strip() == repo and path.strip().replace("\\", "/").lstrip("/") in changed


class Invalidator:
    """Runs the hybrid invalidation pass for a sync result.

    Args:
        kb: The knowledge base.
        syncer: For diffs and logs.
        client: The OpenCode client, or None for the deterministic pass only.
        model: The invalidator model id.
        max_steps: Tool-calling turns allowed for the invalidation pass.
        transcripts_dir: Where invalidation transcripts go.
        context_limit: Compact the pass's conversation before a request estimated
            at this many tokens or more (0 disables compaction).
    """

    def __init__(
        self,
        kb: KBStore,
        syncer: SourceSyncer,
        client: OpenCodeClient | None = None,
        model: str = "",
        *,
        max_steps: int = MAX_STEPS,
        transcripts_dir: str | None = None,
        context_limit: int = DEFAULT_CONTEXT_LIMIT_TOKENS,
    ):
        self.kb = kb
        self.context_limit = context_limit
        self.syncer = syncer
        self.client = client
        self.model = model
        self.max_steps = max_steps
        self.transcripts_dir = transcripts_dir

    async def deterministic(self, repo: str, changed_files: list[str], range_text: str) -> list[tuple[str, str]]:
        """Notes citing a changed file, with the reason to record."""
        changed = {p.replace("\\", "/").lstrip("/") for p in changed_files}
        updates = []
        for note in await self.kb.list_notes():
            if note.stale or note.locked:
                continue
            hits = [s for s in note.sources if _source_matches(s, repo, changed)]
            if hits:
                updates.append((note.path, f"Cited source file(s) changed in {repo} ({range_text})"))
        return updates

    async def agent_pass(
        self,
        repo: str,
        log_stat: str,
        already: list[str],
        range_text: str,
        transcript: Transcript,
    ) -> list[tuple[str, str]]:
        """Asks the small model which other notes the change affects."""
        if self.client is None or not self.model or not log_stat.strip():
            return []
        known = {note.path for note in await self.kb.list_notes() if not note.stale and not note.locked}
        known -= set(already)
        if not known:
            return []
        picked: list[tuple[str, str]] = []

        async def mark_notes_stale(updates: list[dict[str, Any]]) -> Any:
            if not isinstance(updates, list):
                raise ToolError("updates must be a list of {path, reason}")
            accepted, rejected = [], []
            for u in updates:
                path = str((u or {}).get("path", "")).strip()
                reason = str((u or {}).get("reason", "")).strip() or "May be affected"
                if path in known and path not in {p for p, _ in picked}:
                    picked.append((path, f"{reason} ({repo} {range_text})"))
                    accepted.append(path)
                else:
                    rejected.append(path)
            return {"accepted": accepted, "rejected_unknown_or_already_flagged": rejected}

        tool = Tool(
            "mark_notes_stale",
            "Flag KB notes that this change may have made wrong.",
            {"type": "object", "properties": {"updates": {"type": "array", "items": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["path", "reason"],
            }}}, "required": ["updates"]},
            mark_notes_stale,
        )
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": (
                f"Repository: {repo} ({range_text})\n\nCommit log:\n{log_stat}\n\n"
                f"KB index:\n{await self.kb.index_text()}\n\n"
                f"Already flagged: {already or 'none'}"
            )},
        ]
        try:
            await run_agent_loop(
                self.client, model=self.model, messages=messages, tools=[tool, make_time_tool()],
                max_steps=self.max_steps,
                session_id=INVALIDATOR_CACHE_KEY, transcript=transcript, agent="invalidator",
                context=ContextTracker(
                    agent="invalidator", prompt=INVALIDATOR_COMPACTION_PROMPT, limit=self.context_limit,
                ),
            )
        except AiClientError as e:
            transcript.error(f"agent pass failed: {e!r}")
        return picked

    async def run(self, result: SyncResult) -> InvalidationResult:
        """Flags stale notes for one repo update and commits once."""
        out = InvalidationResult(result.repo)
        if not result.changed or not result.old_sha or not result.new_sha:
            return out
        old, new = result.old_sha, result.new_sha
        range_text = f"{old[:7]}..{new[:7]}"
        transcript = Transcript(self.transcripts_dir, "invalidation", repo=result.repo, question=range_text,
                                models={"invalidator": self.model or None})
        session_token = CURRENT_TRANSCRIPT.set(transcript)
        try:
            changed = await asyncio.to_thread(self.syncer.changed_files, result.repo, old, new)
            transcript.event("diff", files=len(changed), sample=changed[:50])
            det = await self.deterministic(result.repo, changed, range_text)
            out.deterministic = [p for p, _ in det]
            log_stat = await asyncio.to_thread(self.syncer.log_stat, result.repo, old, new, MAX_LOG_CHARS)
            agent = await self.agent_pass(result.repo, log_stat, out.deterministic, range_text, transcript)
            out.agent = [p for p, _ in agent]
            out.flagged, out.commit_sha = await self.kb.mark_stale(
                det + agent, f"kb(stale): flag {{n}} notes after {result.repo} {range_text}",
            )
            if out.flagged:
                transcript.side_effect("notes_marked_stale", paths=out.flagged, commit=out.commit_sha)
        except Exception as e:
            logger.error("Invalidation after %s %s failed", result.repo, range_text, exc_info=True)
            out.error = repr(e)
            transcript.error(repr(e))
        finally:
            await transcript.close(f"flagged {len(out.flagged)}", outcome="error" if out.error else "done")
            CURRENT_TRANSCRIPT.reset(session_token)
        return out
