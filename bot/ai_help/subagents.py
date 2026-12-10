"""T3-style subagent delegation for one `!ask` orchestrator session.

The `SubagentManager` gives the Chat Orchestrator five tools — `delegate_task`,
`task_status`, `task_message`, `task_wait`, and `task_cancel` — that replace the
older bespoke `query_live_data`, `request_deep_research`,
`request_knowledge_audit`, and `cancel_pending_task` tools, matching T3's
subagent workflow:

- `data` children are `DataAgent` conversations run as `asyncio` tasks on the
  orchestrator's own loop. They can be steered mid-run and resumed after they
  finish (their saved conversation keeps the KV prompt cache prefix), and their
  partial `DraftDocument` edits roll back if they are cancelled. A `mode='wait'`
  delegation (or `task_wait`) that a caller steer or its own timeout interrupts
  backgrounds the child instead of cancelling it. After a steer the orchestrator
  can read it, acknowledge it, and `task_wait` on the same child again; after a
  timeout `task_wait` refuses to block again (`TASK_WAIT_POLL_REFUSAL`), since
  ending the turn parks reactively for free and polling burns a model turn per
  wait.
- `researcher` and `audit` children go through the existing `ResearchQueue`
  (dedup, per-user cooldown, hourly/daily budget, queue depth). A live parent
  subscribes to the job: when it finishes, the queue wakes the parent cross-loop
  so it can combine live data, verified code findings, and the shared draft
  document into one reply. If the parent session dies first, the queue falls
  back to posting the researcher's answer directly to chat.

Delegation depth is 1: only the orchestrator spawns subagents, never a child.
Wakeup is reactive (an `asyncio.Event`), so a parked orchestrator uses no CPU
and no tokens until a child finishes or the caller steers.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal

from bot.ai_help.client import ToolError
from bot.ai_help.compaction import ContextTracker
from bot.ai_help.document import DocumentSnapshot, DraftDocument
from bot.ai_help.researcher import (
    ResearchJob,
    ResearchQueue,
    ResearchSubscriber,
    post_research_answer,
    record_fallback,
    record_post,
)
from bot.ai_help.transcript import CURRENT_TOOL_CALL, CURRENT_TRANSCRIPT, Transcript, use_transcript
from bot.ai_help.types import (
    MODERATOR_ROLES,
    AskContext,
    AskSession,
    Requester,
    ResearchTicket,
    Tool,
)

if TYPE_CHECKING:
    from bot.ai_help.data_agent import DataAgent

logger = logging.getLogger(__name__)

SubagentType = Literal["data", "researcher", "audit"]
SubagentWorkState = Literal["queued", "running", "completed", "failed", "cancelled"]

MAX_SUBAGENTS_PER_SESSION = 6
MAX_CONCURRENT_DATA_SUBAGENTS = 3
MAX_RESEARCH_SUBAGENTS_PER_SESSION = 2
MAX_FOLLOW_UPS_PER_CHILD = 2
MAX_WAIT_MODE_SECONDS = 45.0
DEFAULT_WAIT_MODE_SECONDS = 30.0
TITLE_FROM_TASK_WORDS = 8
TITLE_FROM_TASK_CHARS = 60
TIMEOUT_BACKGROUND_MESSAGE = (
    "The child is still running in the background (NOT cancelled). Don't wait on it again: "
    "END YOUR TURN now (a short chat line first if the chatter hasn't heard from you). Parking "
    "costs nothing and you are woken with its result the moment it finishes. Use task_message "
    "to steer it or task_cancel to stop it."
)
STEER_BACKGROUND_MESSAGE = (
    "The child moved to the background (NOT cancelled) so you can read the caller's new "
    "message. Acknowledge it (e.g. send_chat_update), then task_wait to wait for this child "
    "again, task_message to steer it, task_cancel to stop it, or end your turn to keep waiting "
    "in the background."
)
TASK_WAIT_POLL_REFUSAL = (
    "Not waiting again: this child's last wait already timed out and it is still running. "
    "Polling it with task_wait burns a full model turn per wait. END YOUR TURN now; parking "
    "costs nothing and you are woken with its result the moment it finishes."
)
NOTICE_DRAFT_CHARS = 8_000
SUMMARY_PREVIEW_CHARS = 4_000
# Session digest caps. Guesses (no live transcripts to measure against); tune here.
DIGEST_SUMMARY_CHARS = 300
DIGEST_TASK_CHARS = 500
DIGEST_RUN_ANSWER_CHARS = 2_000
DIGEST_TOTAL_ANSWER_CHARS = 10_000
DIGEST_MIN_KEPT_ANSWER_CHARS = 200
FINISHED_RESEARCH_ANSWER_CHARS = 600
PRIVATE_DATA_TOOL = "get_town_bot_state"

_FENCE_RE = re.compile(r"<{3,}|>{3,}")

ResearchSubmit = Callable[..., ResearchTicket]

# Fallback posts run after their session ended; keep them referenced until they finish.
_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()


def _clean_fence(text: str) -> str:
    """Neutralize `<<<`/`>>>` fences inside untrusted injected content."""
    return _FENCE_RE.sub(lambda m: m.group(0)[:2], text)


def _compact(text: str | None, limit: int = 80) -> str:
    return " ".join(str(text or "").split())[:limit]


def _cap(text: str | None, limit: int) -> str | None:
    """Strip and cut text to `limit` chars (ending in an ellipsis), keeping line breaks."""
    clean = str(text or "").strip()
    if not clean:
        return None
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def title_from_task(brief: str) -> str:
    """A short status-line title derived from a task brief, for a missing `title`.

    Args:
        brief: The whitespace-normalized task brief.

    Returns:
        Its first `TITLE_FROM_TASK_WORDS` words, cut to `TITLE_FROM_TASK_CHARS`
        chars, with an ellipsis when anything was cut.
    """
    words = brief.split()
    title = " ".join(words[:TITLE_FROM_TASK_WORDS]).rstrip(".,;:!?")
    cut = len(words) > TITLE_FROM_TASK_WORDS
    if len(title) > TITLE_FROM_TASK_CHARS:
        title = title[: TITLE_FROM_TASK_CHARS - 1].rstrip()
        cut = True
    return f"{title}…" if cut and title else title


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _trim_digest_answers(entries: list[dict[str, Any]], budget: int) -> None:
    """Cut run answers across all entries to `budget` chars in total, oldest runs first.

    A run cut below `DIGEST_MIN_KEPT_ANSWER_CHARS` loses its answer entirely;
    otherwise its answer is shortened. Either way it is marked `answer_trimmed`.
    """
    runs = [run for entry in entries for run in entry.get("runs") or () if run.get("answer")]
    total = sum(len(run["answer"]) for run in runs)
    if total <= budget:
        return
    runs.sort(key=lambda run: str(run.get("finished_at") or ""))
    for run in runs:
        excess = total - budget
        if excess <= 0:
            break
        answer = run["answer"]
        keep = len(answer) - excess
        if keep < DIGEST_MIN_KEPT_ANSWER_CHARS:
            run["answer"] = None
            total -= len(answer)
        else:
            run["answer"] = answer[: keep - 1] + "…"
            total -= excess
        run["answer_trimmed"] = True


@dataclass
class SubagentRecord:
    """One delegated child task within a single orchestrator session.

    Attributes:
        task_id: Short session-local id (`"t1"`, `"t2"`, ...) for the model.
        agent: Which specialist this is (`data`, `researcher`, or `audit`).
        title: Short human-readable label for status lines and transcripts.
        task: The self-contained brief handed to the child.
        state: `queued`, `running`, `completed`, `failed`, or `cancelled`.
        summary: The child's answer summary once it finished.
        error: Why the child failed, when it did.
        delivered: Whether the parent model has already seen the summary.
        draft_title: A researcher/audit child's drafted document title.
        draft_content: That draft's full Markdown content.
        draft_widgets: The ids of that draft's widgets that were added to the
            shared document.
        skipped_widgets: The ids of that draft's widgets that weren't added
            (their ids were taken, or they'd break the document's limits).
        notes_written: KB note paths a researcher/audit child wrote.
        messages: The saved DataAgent conversation, for `task_message` resumes.
        follow_up_count: Resumes run on this child so far, across every turn of
            the `!ask` thread.
        turn_follow_ups: Resumes run on this child during the current turn (the
            `MAX_FOLLOW_UPS_PER_CHILD` limit is per turn).
        context: The data conversation's context tracker, kept with `messages`.
        seeded: Whether the child came from an earlier turn of a resumed thread.
        seed_runs: How many of `runs` happened in earlier turns.
        runs: One entry per finished run, oldest first: `{question, answer, state,
            finished_at}` (wall-clock ISO), plus `error` for failed runs. The first
            run's question is the brief; resumes use the follow-up text.
        run_question: The question of the run in progress.
        used_private_data: Whether any run read the caller's private data.
        steer_inbox: Steering messages waiting for the child's next step.
        wait_timed_out: Whether the latest inline wait on this running child
            ended by timeout; `task_wait` then refuses to block again until a
            steer interrupts a wait, the child is steered, or it is resumed.
        doc_snapshot: Document state before a data child's edits (rollback).
        edit_token: The data child's document edit token (rollback).
        research_job_id: The linked `ResearchQueue` job id, if any.
        session_id: The child's own transcript id: a data child's latest run, or
            a researcher/audit child's job session.
        transcript: A data child's transcript for its latest run.
        asyncio_task: The running `asyncio` task for data children.
        town: Optional target town for data children, and for researcher/audit
            children whose brief is about that town's live state.
        target_user: Optional target player for data children, and for
            researcher/audit children whose brief is about that player's live state.
        created_at: Monotonic creation time.
        started_at: Monotonic start time, when it started.
        finished_at: Monotonic finish time, when it finished.
    """

    task_id: str
    agent: SubagentType
    title: str
    task: str
    state: SubagentWorkState = "queued"
    summary: str | None = None
    error: str | None = None
    delivered: bool = False
    draft_title: str | None = None
    draft_content: str | None = None
    draft_widgets: list[str] = field(default_factory=list)
    skipped_widgets: list[str] = field(default_factory=list)
    notes_written: list[str] = field(default_factory=list)
    messages: list[dict[str, Any]] | None = None
    follow_up_count: int = 0
    turn_follow_ups: int = 0
    context: ContextTracker | None = None
    seeded: bool = False
    seed_runs: int = 0
    runs: list[dict[str, Any]] = field(default_factory=list)
    run_question: str | None = None
    used_private_data: bool = False
    steer_inbox: deque[str] = field(default_factory=deque)
    wait_timed_out: bool = False
    doc_snapshot: DocumentSnapshot | None = None
    edit_token: str | None = None
    research_job_id: str | None = None
    session_id: str | None = None
    transcript: Transcript | None = None
    asyncio_task: asyncio.Task[str] | None = None
    town: str | None = None
    target_user: str | None = None
    created_at: float = field(default_factory=time.monotonic)
    started_at: float | None = None
    finished_at: float | None = None

    def drain_steer(self) -> list[str]:
        """Drain and return steering messages queued for this child."""
        out: list[str] = []
        while self.steer_inbox:
            out.append(self.steer_inbox.popleft())
        return out

    def work_state(self, queue: ResearchQueue | None) -> str:
        """The live work state, consulting the queue for research children."""
        if self.research_job_id and queue is not None and self.state in ("queued", "running"):
            job = queue.get_job(self.research_job_id)
            if job is not None:
                return job.status if job.status in ("queued", "running") else self.state
        return self.state

    def add_run(self, answer: str | None, state: str, error: str | None = None) -> None:
        """Record one finished run (answer, failure, or cancellation)."""
        run: dict[str, Any] = {
            "question": self.run_question or self.task,
            "answer": answer,
            "state": state,
            "finished_at": _utc_now_iso(),
        }
        if self.session_id:
            run["session_id"] = self.session_id
        if error:
            run["error"] = error
        self.runs.append(run)

    def elapsed_s(self, now: float | None = None) -> float:
        """Seconds since the child started (or was created), rounded to 1 decimal."""
        current = time.monotonic() if now is None else now
        return round(max(0.0, current - (self.started_at or self.created_at)), 1)


def format_completion_notice(record: SubagentRecord) -> str:
    """Format one finished child as a wakeup message for the parent model.

    Args:
        record: The finished (completed, failed, or cancelled) subagent record.

    Returns:
        The notice text to inject as a user message.
    """
    head = f'[Subagent {record.task_id} ({record.agent}: "{record.title}") {record.state}]'
    if record.state == "completed":
        body = _compact(record.summary, SUMMARY_PREVIEW_CHARS) or "(no summary returned)"
        if record.draft_content:
            draft = _clean_fence(record.draft_content[:NOTICE_DRAFT_CHARS])
            if len(record.draft_content) > NOTICE_DRAFT_CHARS:
                draft += "\n… (draft truncated; read the rest with task_status)"
            body += (
                f"\nThe subagent drafted a Markdown document titled {record.draft_title!r}. "
                "Its content is between the DOC fences below — merge it into the shared document "
                "tool (or adapt it) when writing your final reply.\n"
                f"<<<DOC\n{draft}\nDOC>>>"
            )
        elif record.draft_title:
            body += f"\nThe subagent drafted a document titled {record.draft_title!r}."
        if record.draft_widgets:
            body += (
                f"\nIts widgets were added to the shared document: {', '.join(record.draft_widgets)}. "
                "Place each with its own ::widget[id] line, or remove the ones you don't use."
            )
        if record.skipped_widgets:
            body += (
                f"\nThese widgets of its draft couldn't be added (the id is taken or the document "
                f"would be too big): {', '.join(record.skipped_widgets)}."
            )
        if record.notes_written:
            body += f"\nKB notes written: {', '.join(record.notes_written)}"
        return f"{head}\n{body}"
    if record.state == "failed":
        return (
            f"{head}\nIt failed: {record.error or 'unknown error'}. "
            "Answer from what you already have, or say plainly you couldn't verify it."
        )
    return f"{head}\nIt was stopped before finishing."


class SubagentManager:
    """Session-scoped registry and reactive wakeup engine for subagents.

    Args:
        ctx: Trusted facts about the caller.
        question: The caller's (combined) question, for research briefs.
        transcript: The session transcript for delegation events.
        session_id: The orchestrator session id.
        session: The live steering session, when there is one.
        doc: The shared session draft document, when drafts are enabled.
        data_agent: The DataAgent backing `data` children, or None.
        submit_research: `(topic, reason, path, ctx, question, parent_id, requester=..., town=..., target_user=...) -> ticket`.
        submit_audit: Same shape as `submit_research` for audit jobs.
        research_queue: The queue, for job lookup and subscribe/cancel.
        cancel_research: `(job_id, ctx, reason) -> result dict`.
        list_pending_tasks: `(ctx) -> pending job dicts` for `task_status`.
        make_send: `(ctx) -> send(text)` fallback chat sender for research requesters.
        cache_key: The id data conversations send for KV prompt-cache routing
            (`<cache_key>-data`): the `!ask` thread id, so a resumed turn reuses the
            cache. `session_id` when None.
    """

    def __init__(
        self,
        *,
        ctx: AskContext,
        question: str,
        transcript: Transcript,
        session_id: str,
        session: AskSession | None = None,
        doc: DraftDocument | None = None,
        data_agent: DataAgent | None = None,
        submit_research: ResearchSubmit | None = None,
        submit_audit: ResearchSubmit | None = None,
        research_queue: ResearchQueue | None = None,
        cancel_research: Callable[[str | None, AskContext, str | None], dict[str, Any]] | None = None,
        list_pending_tasks: Callable[[AskContext], list[dict[str, Any]]] | None = None,
        make_send: Callable[[AskContext], Callable[[str], Awaitable[None]]] | None = None,
        cache_key: str | None = None,
    ):
        self._ctx = ctx
        self._cache_key = cache_key or session_id
        self._question = question
        self._transcript = transcript
        self._session_id = session_id
        self._session = session
        self._doc = doc
        self._data_agent = data_agent
        self._submit_research = submit_research
        self._submit_audit = submit_audit
        self._queue = research_queue
        self._cancel_research = cancel_research
        self._list_pending_tasks = list_pending_tasks
        self._make_send = make_send
        self._lock = threading.Lock()
        self._records: list[SubagentRecord] = []
        self._next_id = 1
        self._closed = False
        self._wake_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._job_requesters: dict[str, list[Requester]] = {}
        self.first_ticket: ResearchTicket | None = None
        try:
            self._loop = asyncio.get_running_loop()
            self._wake_event = asyncio.Event()
        except RuntimeError:
            pass

    # Helpers

    def _effective_ctx(self) -> AskContext:
        return self._session.latest_context() if self._session is not None else self._ctx

    def _combined_question(self) -> str:
        if self._session is not None:
            return self._session.combined_question(self._question)
        return self._question

    def _is_moderator(self) -> bool:
        return self._effective_ctx().caller_role in MODERATOR_ROLES

    def _record(self, task_id: str | None) -> SubagentRecord | None:
        clean = str(task_id or "").strip()
        if not clean:
            return None
        with self._lock:
            return next((r for r in self._records if r.task_id == clean), None)

    def _wake(self) -> None:
        if self._wake_event is not None:
            self._wake_event.set()

    def _new_record(self, agent: SubagentType, title: str, task: str) -> SubagentRecord:
        with self._lock:
            record = SubagentRecord(task_id=f"t{self._next_id}", agent=agent, title=title, task=task)
            self._next_id += 1
            self._records.append(record)
        return record

    def _log_spawn(self, record: SubagentRecord, **extra: Any) -> None:
        """One `subagent_spawn` line, with the ids that link to the child's own transcript."""
        self._transcript.event(
            "subagent_spawn", task_id=record.task_id, agent=record.agent, title=record.title,
            brief=record.task, child_session_id=record.session_id,
            **{k: v for k, v in extra.items() if v is not None},
        )

    def _check_caps(self, agent: SubagentType) -> None:
        with self._lock:
            # Children seeded from earlier turns don't count: the cap is per turn.
            if sum(1 for r in self._records if not r.seeded) >= MAX_SUBAGENTS_PER_SESSION:
                raise ToolError(
                    f"Subagent limit for this question reached ({MAX_SUBAGENTS_PER_SESSION}); "
                    "work with the results you already have."
                )
            if agent == "data":
                live_data = sum(1 for r in self._records if r.agent == "data" and r.state in ("queued", "running"))
                if live_data >= MAX_CONCURRENT_DATA_SUBAGENTS:
                    raise ToolError(
                        f"Too many concurrent data lookups ({MAX_CONCURRENT_DATA_SUBAGENTS}); "
                        "wait for one to finish or cancel one with task_cancel."
                    )
            else:
                research = sum(1 for r in self._records if r.agent in ("researcher", "audit"))
                if research >= MAX_RESEARCH_SUBAGENTS_PER_SESSION:
                    raise ToolError(
                        f"Only {MAX_RESEARCH_SUBAGENTS_PER_SESSION} background code checks fit one question; "
                        "cancel one with task_cancel or answer from what you have."
                    )

    # delegate_task

    async def delegate(
        self,
        *,
        agent: str,
        title: str | None = None,
        task: str,
        mode: str = "async",
        timeout_s: float | None = None,
        town: str | None = None,
        target_user: str | None = None,
        existing_note_path: str | None = None,
        suspected_issue: str | None = None,
    ) -> dict[str, Any]:
        """Start one specialist child with a self-contained brief.

        Args:
            agent: `"data"`, `"researcher"`, or `"audit"`.
            title: Short 3-8 word label for status lines; derived from `task`
                (`title_from_task`) when omitted or blank.
            task: Self-contained instructions for the child.
            mode: `"async"` (default) returns immediately; `"wait"` blocks for
                quick `data` results up to `timeout_s` (max 45s) without
                cancelling the child on timeout or steer.
            timeout_s: Wait-mode timeout (default 30, capped at 45).
            town: Optional target town name for `data` children, and for
                `researcher`/`audit` children whose brief needs live town state.
            target_user: Optional target player login for `data` children, and
                for `researcher`/`audit` children whose brief is about that
                player's live state (such jobs are personalized and only dedup
                within the same caller).
            existing_note_path: Optional KB note path for researcher/audit children.
            suspected_issue: Optional reported inaccuracy hint for audit children.

        Returns:
            The delegation result for the model.
        """
        agent_norm = str(agent or "").strip().lower()
        if agent_norm not in ("data", "researcher", "audit"):
            raise ToolError("agent must be one of: data, researcher, audit")
        brief = " ".join(str(task or "").split())
        if not brief:
            raise ToolError("Pass a self-contained task brief for the child agent")
        clean_title = _compact(title, 80) or title_from_task(brief)
        mode_norm = str(mode or "async").strip().lower()
        if mode_norm not in ("async", "wait"):
            raise ToolError("mode must be 'async' or 'wait'")
        self._check_caps(agent_norm)  # type: ignore[arg-type]

        if agent_norm == "data":
            if self._data_agent is None:
                raise ToolError("Live data isn't available")
            record = self._new_record("data", clean_title, brief)
            record.town = _compact(town, 100) or None
            record.target_user = _compact(target_user, 50) or None
            self._start_data_child(record)
            self._log_spawn(record, town=record.town, target_user=record.target_user)
            if mode_norm == "wait":
                return await self._await_child(record, timeout_s)
            return self._async_result(record)

        return await self._delegate_research(
            agent_norm, clean_title, brief,  # type: ignore[arg-type]
            existing_note_path=existing_note_path, suspected_issue=suspected_issue, mode=mode_norm,
            town=_compact(town, 100) or None, target_user=_compact(target_user, 50) or None,
        )

    def _async_result(self, record: SubagentRecord) -> dict[str, Any]:
        """The standard background-started result for one child."""
        if record.agent == "data":
            note = (
                "Data lookup running in the background. Keep working, or end your turn to be woken "
                "with its result. Manage it with task_status/task_message/task_cancel."
            )
        else:
            note = (
                "Background code check accepted. Write a short chat ack and END YOUR TURN — you "
                "will be woken with the verified result when it finishes."
            )
        out: dict[str, Any] = {
            "task_id": record.task_id,
            "agent": record.agent,
            "title": record.title,
            "status": "running" if record.state == "running" else "queued",
            "note": note,
        }
        if record.research_job_id:
            out["research_job_id"] = record.research_job_id
        return out

    def _child_transcript(self, record: SubagentRecord, question: str, resumed_from: str | None = None) -> Transcript:
        """A data child's own transcript for one run, linked to this session.

        A resumed run's header names the session of the run it continues
        (`resumed_from`), which may belong to an earlier turn of the thread.
        """
        ctx = self._effective_ctx()
        return Transcript(
            self._transcript.directory, "data", parent=self._transcript,
            channel=ctx.channel_name, caller=ctx.caller_username, caller_role=ctx.caller_role,
            channel_id=ctx.channel_id, caller_user_id=ctx.caller_user_id,
            question=question, parent_session_id=self._session_id, task_id=record.task_id,
            title=record.title, town=record.town, target_user=record.target_user,
            follow_up=record.follow_up_count or None,
            resumed_from=resumed_from,
            models={"data": getattr(self._data_agent, "model", None)},
        )

    def _start_data_child(self, record: SubagentRecord, question: str | None = None) -> None:
        """Launch (or resume) a data child's DataAgent conversation as a task.

        Each run gets its own transcript (trigger `data`), linked to this session by
        `parent_session_id` and `task_id`; its tool calls go there.
        """
        assert self._data_agent is not None
        record.edit_token = uuid.uuid4().hex[:8] if self._doc is not None else None
        record.doc_snapshot = self._doc.snapshot() if self._doc is not None else None
        record.state = "running"
        record.wait_timed_out = False
        record.started_at = time.monotonic()
        record.finished_at = None
        record.run_question = question or record.task
        resumed = record.messages is not None
        previous = record.session_id if resumed else None
        child = self._child_transcript(record, record.run_question, resumed_from=previous)
        record.transcript = child
        record.session_id = child.session_id
        if resumed:
            child.event(
                "resumed", task_id=record.task_id, follow_up=record.follow_up_count,
                resumed_from=previous, earlier_runs=len(record.runs),
                from_earlier_turn=record.seeded and len(record.runs) <= record.seed_runs,
                messages=len(record.messages or []),
            )
        if record.context is None:
            new_context = getattr(self._data_agent, "new_context", None)
            record.context = new_context() if callable(new_context) else None

        async def _run() -> str:
            # This task copied the context of the tool call that started it.
            __ = CURRENT_TOOL_CALL.set(None)
            __ = CURRENT_TRANSCRIPT.set(child)
            answer = ""
            outcome = "error"
            try:
                if record.messages is None:
                    record.messages = self._data_agent.build_initial_messages(
                        record.task, self._effective_ctx(),
                        town=record.town, target_user=record.target_user, document=self._doc,
                    )
                extra: dict[str, Any] = {}
                if record.context is not None:
                    # This run's question (the brief or the follow-up) is the last message.
                    record.context.turn_start_index = len(record.messages) - 1
                    extra["context"] = record.context
                answer = await self._data_agent.run_conversation(
                    record.messages, self._effective_ctx(),
                    transcript=child, session_id=self._cache_key,
                    document=self._doc, edit_token=record.edit_token,
                    drain_steer=record.drain_steer,
                    **extra,
                )
                outcome = "answered"
                return answer
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except Exception as e:
                child.error(repr(e))
                raise
            finally:
                __ = child.finish(answer or None, outcome=outcome)

        record.asyncio_task = asyncio.create_task(
            _run(), name=f"ai-help-subagent-{record.task_id}",
        )
        record.asyncio_task.add_done_callback(lambda task, r=record: self._on_data_done(r, task))

    def _on_data_done(self, record: SubagentRecord, task: asyncio.Task[str]) -> None:
        """Record one data child's completion (or failure) and wake the parent."""
        try:
            if record.transcript is not None and record.transcript.used_tool(PRIVATE_DATA_TOOL):
                record.used_private_data = True
            if task.cancelled():
                with self._lock:
                    record.add_run(None, "cancelled")
                if record.transcript is not None:
                    # A task cancelled before it started never ran its own finally.
                    __ = record.transcript.finish(outcome="cancelled")
                return
            exc = task.exception()
            with self._lock:
                if exc is not None:
                    record.state = "failed"
                    record.error = repr(exc)
                    record.add_run(None, "failed", record.error)
                else:
                    record.state = "completed"
                    record.summary = task.result()
                    record.add_run(record.summary, "completed")
                    record.delivered = False
                record.finished_at = time.monotonic()
                state = record.state
                summary_text = record.summary or record.error
            self._transcript.event(
                "subagent_complete", task_id=record.task_id, agent=record.agent,
                state=state, summary=_compact(summary_text, 300), child_session_id=record.session_id,
            )
        except Exception:
            logger.warning("Subagent completion bookkeeping failed for %s", record.task_id, exc_info=True)
        self._wake()

    async def _await_child(self, record: SubagentRecord, timeout_s: float | None) -> dict[str, Any]:
        """Wait-mode: await one running child up to the cap, without cancelling it.

        A timeout marks the record `wait_timed_out` (so `task_wait` won't poll
        it) and tells the model to end its turn; a steer clears the mark, since
        waiting again after acknowledging the caller is legitimate.
        """
        wait_s = MAX_WAIT_MODE_SECONDS
        if timeout_s is not None:
            try:
                wait_s = min(max(0.01, float(timeout_s)), MAX_WAIT_MODE_SECONDS)
            except (TypeError, ValueError):
                wait_s = DEFAULT_WAIT_MODE_SECONDS
        child_task = record.asyncio_task
        assert child_task is not None
        steer_task = (
            asyncio.create_task(self._session.wait_for_steer(), name=f"ai-help-sub-wait-{record.task_id}")
            if self._session is not None else None
        )
        try:
            pending = {child_task, steer_task} if steer_task is not None else {child_task}
            done, _pending = await asyncio.wait(pending, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (steer_task,):
                if task is not None and not task.done():
                    __ = task.cancel()
            if steer_task is not None:
                __ = await asyncio.gather(steer_task, return_exceptions=True)
        if child_task in done:
            return self._child_result(record)
        reason = "steer" if steer_task is not None and steer_task in done else "timeout"
        record.wait_timed_out = reason == "timeout"
        self._transcript.event(
            "subagent_backgrounded", task_id=record.task_id, agent=record.agent, reason=reason,
        )
        out: dict[str, Any] = {
            "task_id": record.task_id,
            "agent": record.agent,
            "title": record.title,
            "status": "running",
            "interrupted_by": reason,
            "message": STEER_BACKGROUND_MESSAGE if reason == "steer" else TIMEOUT_BACKGROUND_MESSAGE,
        }
        if reason == "timeout":
            out["next"] = "end_turn"
        return out

    def _child_result(self, record: SubagentRecord) -> dict[str, Any]:
        """The completed/failed payload for one child, marking it delivered."""
        out: dict[str, Any] = {
            "task_id": record.task_id,
            "agent": record.agent,
            "title": record.title,
            "status": record.state,
        }
        if record.state == "completed":
            record.delivered = True
            out["summary"] = _compact(record.summary, SUMMARY_PREVIEW_CHARS)
            if self._doc is not None and record.doc_snapshot is not None:
                if self._doc.version != record.doc_snapshot.version:
                    out["document_updated"] = True
        elif record.state == "failed":
            out["error"] = record.error
        return out

    async def _delegate_research(
        self,
        agent: SubagentType,
        title: str,
        brief: str,
        *,
        existing_note_path: str | None,
        suspected_issue: str | None,
        mode: str,
        town: str | None = None,
        target_user: str | None = None,
    ) -> dict[str, Any]:
        """Queue a researcher/audit child through the ResearchQueue and subscribe.

        `town` and `target_user` travel with the job so the researcher knows which
        live town/player its brief is about; `target_user` marks the job
        personalized, which limits deduplication to the same caller.
        """
        submit = self._submit_research if agent == "researcher" else self._submit_audit
        if submit is None:
            return {
                "status": "disabled",
                "queued": False,
                "message": (
                    "NOT queued (deep code lookups are disabled). Do NOT tell the user you are "
                    "looking into it; answer from your notes if you can, or say so plainly."
                ),
            }
        eff_ctx = self._effective_ctx()
        question = self._combined_question()
        send = self._make_send(eff_ctx) if self._make_send is not None else None
        requester = Requester(eff_ctx, question, send, self._session_id)
        reason = f"!ask: {self._question}"
        if agent == "researcher":
            ticket = submit(
                brief, reason, existing_note_path, eff_ctx, question, self._session_id,
                requester=requester, town=town, target_user=target_user,
            )
        else:
            ticket = submit(
                brief, suspected_issue, existing_note_path, eff_ctx, question, self._session_id,
                requester=requester, town=town, target_user=target_user,
            )
        if self.first_ticket is None:
            self.first_ticket = ticket
        if ticket.status not in ("queued", "already_in_progress"):
            return ticket.as_dict()
        record = self._new_record(agent, title, brief)
        record.research_job_id = ticket.job_id
        record.state = "queued"
        record.town = town
        record.target_user = target_user
        if self.first_ticket is None:
            self.first_ticket = ticket
        job = self._queue.get_job(ticket.job_id) if self._queue is not None else None
        if job is not None:
            record.session_id = job.session_id
            self._subscribe(job, requester, record)
            if job.status == "running":
                record.state = "running"
                record.started_at = record.started_at or time.monotonic()
        self._log_spawn(
            record, research_job_id=ticket.job_id, status=ticket.status, position=ticket.position,
            town=town, target_user=target_user,
        )
        out = self._async_result(record)
        if ticket.position is not None:
            out["position"] = ticket.position
        if mode == "wait":
            out["note"] = (
                "Background code checks take minutes, so waiting here is capped. Write a short chat "
                "ack and END YOUR TURN instead — you will be woken with the verified result."
            )
        return out

    def _subscribe(self, job: ResearchJob, requester: Requester, record: SubagentRecord | None = None) -> None:
        """Register this manager as a live parent subscriber on a research job."""
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        if self._wake_event is None:
            self._wake_event = asyncio.Event()
        subscriber = ResearchSubscriber(
            loop=self._loop,
            notify=self.on_research_done,
            is_alive=lambda: not self._closed,
            adopt_requesters=[requester],
            owner=self,
            transcript=self._transcript,
            task_id=record.task_id if record is not None else None,
        )
        if job.parent_task_id is None and record is not None and job.status == "queued":
            job.parent_task_id = record.task_id
        job.subscribers.append(subscriber)
        self._job_requesters.setdefault(job.id, []).append(requester)

    def on_research_done(self, job: ResearchJob) -> None:
        """Cross-loop completion callback from the ResearchQueue (on this loop)."""
        # Scheduled from the research job's context: log under this session instead.
        with use_transcript(self._transcript):
            self._on_research_done(job)

    def _on_research_done(self, job: ResearchJob) -> None:
        if self._closed:
            self._fallback_post(job)
            return
        with self._lock:
            record = next((r for r in self._records if r.research_job_id == job.id), None)
            if record is None or record.state in ("completed", "failed", "cancelled"):
                return
            if job.status == "done":
                record.state = "completed"
                record.summary = job.answer
            elif job.status == "failed":
                record.state = "failed"
                record.error = job.error or "research failed"
            elif job.status == "cancelled":
                record.state = "cancelled"
            else:
                return
            record.draft_title = job.draft_title
            record.draft_content = job.draft_content
            if job.draft_widgets:
                added = (self._doc.adopt_widgets(job.draft_widgets, agent="researcher")
                         if self._doc is not None else [])
                record.draft_widgets = added
                record.skipped_widgets = [w.id for w in job.draft_widgets if w.id not in added]
            record.notes_written = list(job.notes_written)
            record.add_run(record.summary, record.state, record.error)
            # The job's transcript isn't a child of this one, so its private
            # lookups don't reach this session's `used_tool`: carry them here.
            job_transcript = job.transcript
            if job_transcript is not None and job_transcript.used_tool(PRIVATE_DATA_TOOL):
                record.used_private_data = True
            record.delivered = False
            record.finished_at = time.monotonic()
            task_id = record.task_id
            agent = record.agent
            state = record.state
            summary_text = record.summary or record.error
        self._transcript.event(
            "subagent_complete", task_id=task_id, agent=agent,
            state=state, summary=_compact(summary_text, 300),
            research_job_id=job.id, research_session_id=job.session_id,
        )
        self._wake()

    def _fallback_post(self, job: ResearchJob) -> None:
        """The parent died before delivery: post the answer directly to chat.

        Both transcripts (closed by now) record it: this session gets a late
        `subagent_complete` and a `fallback_post` per post, the job's gets `posted`.
        """
        requesters = [r for r in self._job_requesters.get(job.id, []) if r.send is not None]
        with self._lock:
            record = next((r for r in self._records if r.research_job_id == job.id), None)
        task_id = record.task_id if record is not None else None
        text = job.answer if job.status == "done" and job.answer and job.answer.strip() else None
        if not text or not requesters:
            record_fallback(self._transcript, job, task_id, None, None)
            return

        async def _post() -> None:
            for requester in requesters:
                error: str | None = None
                try:
                    await post_research_answer(requester, text, job=job)
                except Exception as e:
                    error = repr(e)
                    logger.warning(
                        "Fallback research post failed for %s", requester.context.channel_name, exc_info=True,
                    )
                record_post(job, requester, error)
                record_fallback(self._transcript, job, task_id, requester, error)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(_post(), name="ai-help-research-fallback")
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)

    # task_status

    async def status(self, task_id: str | None = None) -> dict[str, Any]:
        """Inspect one child by task_id, or list every child in this session.

        Args:
            task_id: One child's id, or None to list them all.

        Returns:
            One child's status view, or the session's child list.

        Raises:
            ToolError: No child with this task_id.
        """
        now = time.monotonic()
        if task_id is not None and str(task_id).strip():
            record = self._record(task_id)
            if record is None:
                raise ToolError(f"No subagent with task_id {task_id!r} in this session.")
            out: dict[str, Any] = {
                "task_id": record.task_id,
                "agent": record.agent,
                "title": record.title,
                "work_state": record.work_state(self._queue),
                "elapsed_s": record.elapsed_s(now),
                "follow_ups_left": max(0, MAX_FOLLOW_UPS_PER_CHILD - record.turn_follow_ups),
            }
            if record.state == "completed":
                record.delivered = True
                out["summary"] = _compact(record.summary, SUMMARY_PREVIEW_CHARS)
            elif record.state == "failed":
                out["error"] = record.error
            elif record.state == "cancelled":
                out["note"] = "Cancelled; start a new one with delegate_task if you still need it."
            if record.draft_title:
                out["document_updated"] = True
                out["draft_title"] = record.draft_title
            if record.research_job_id:
                out["research_job_id"] = record.research_job_id
            return out
        with self._lock:
            records = list(self._records)
        children = [
            {
                "task_id": r.task_id,
                "agent": r.agent,
                "title": r.title,
                "work_state": r.work_state(self._queue),
                "elapsed_s": r.elapsed_s(now),
                "summary": _compact(r.summary, 300) if r.state == "completed" and not r.delivered else None,
            }
            for r in records
        ]
        out = {"children": children, "count": len(children)}
        if self._list_pending_tasks is not None:
            pending = self._list_pending_tasks(self._effective_ctx())
            if pending:
                out["other_pending_tasks"] = pending
        if children:
            out["note"] = (
                "Never poll running tasks with task_status in a loop — continue other work or end "
                "your turn to wait for the completion wakeup."
            )
        return out

    # task_message

    async def message(
        self,
        task_id: str,
        message: str,
        *,
        mode: str = "async",
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Steer a running child or resume a completed data child with a follow-up.

        Args:
            task_id: The child to message.
            message: The follow-up or steering instruction.
            mode: `"async"` returns immediately; `"wait"` waits briefly for data children.
            timeout_s: Wait-mode timeout (default 30, capped at 45).

        Returns:
            The steering/resume result for the model.

        Raises:
            ToolError: No such child, empty message, child finished badly, or limits hit.
        """
        record = self._record(task_id)
        if record is None:
            raise ToolError(f"No subagent with task_id {task_id!r} in this session.")
        msg = " ".join(str(message or "").split())
        if not msg:
            raise ToolError("Pass a non-empty message for the child.")
        self._transcript.event(
            "subagent_message", task_id=record.task_id, agent=record.agent, text=msg,
        )
        if record.state in ("cancelled", "failed"):
            raise ToolError(
                f"Subagent {record.task_id} already {record.state}; start a fresh one with delegate_task."
            )
        if record.agent == "data":
            return await self._message_data(record, msg, mode=mode, timeout_s=timeout_s)
        return self._message_research(record, msg)

    async def _message_data(self, record: SubagentRecord, msg: str, *, mode: str, timeout_s: float | None) -> dict[str, Any]:
        """Steer a running data child, or resume a completed one with its saved chat.

        With `mode="wait"` on a running child, the steer is queued and the call
        then blocks for the child's result like `delegate_task(mode="wait")`.
        """
        if record.state == "running":
            record.steer_inbox.append(msg)
            # A steer changes the child's work, so one more inline wait is fair.
            record.wait_timed_out = False
            if str(mode or "async").strip().lower() == "wait":
                return await self._await_child(record, timeout_s)
            return {
                "task_id": record.task_id,
                "status": "steered",
                "note": "The data lookup will read this on its next step.",
            }
        if record.state != "completed":
            raise ToolError(f"Subagent {record.task_id} is {record.state}; start a new one with delegate_task.")
        if record.turn_follow_ups >= MAX_FOLLOW_UPS_PER_CHILD:
            raise ToolError(
                f"task_message limit reached for {record.task_id} "
                f"({MAX_FOLLOW_UPS_PER_CHILD} follow-ups per child); start a new one with delegate_task."
            )
        if record.messages is None:
            raise ToolError(f"Subagent {record.task_id} can't be resumed; start a new one with delegate_task.")
        record.follow_up_count += 1
        record.turn_follow_ups += 1
        record.messages.append({
            "role": "user",
            "content": (
                "Follow-up from the parent assistant (trusted):\n"
                f"<<<\n{msg}\n>>>\nAnswer this follow-up using the data tools."
            ),
        })
        self._start_data_child(record, msg)
        self._transcript.event(
            "subagent_resume", task_id=record.task_id, agent=record.agent, child_session_id=record.session_id,
        )
        if str(mode or "async").strip().lower() == "wait":
            return await self._await_child(record, timeout_s)
        return {
            "task_id": record.task_id,
            "status": "running",
            "note": "The data child resumed with its earlier context and is running in the background.",
        }

    def _message_research(self, record: SubagentRecord, msg: str) -> dict[str, Any]:
        """Steer a queued or running researcher/audit child through its job."""
        if self._queue is None or record.research_job_id is None:
            raise ToolError("This background check is no longer manageable.")
        job = self._queue.get_job(record.research_job_id)
        if job is None or job.status not in ("queued", "running"):
            raise ToolError(self._finished_research_note(record, job))
        if job.status == "queued":
            if len(job.requesters) > 1 and not self._is_moderator():
                raise ToolError(
                    "Other viewers also asked for this same check, so its brief can't be changed now; "
                    "wait for it to finish and ask a follow-up then."
                )
            job.extra_instructions.append(msg)
            return {
                "task_id": record.task_id,
                "status": "steered",
                "note": "Clarification queued; it will be included when the check starts.",
            }
        if len(job.requesters) > 1 and not self._is_moderator():
            raise ToolError(
                "Other viewers are deduplicated onto this same running check, so it can't be steered "
                "mid-run; wait for its result and ask a follow-up then."
            )
        job.steer_inbox.append(msg)
        return {
            "task_id": record.task_id,
            "status": "steered",
            "note": "The running check will read this on its next step.",
        }

    @staticmethod
    def _finished_research_note(record: SubagentRecord, job: ResearchJob | None) -> str:
        """Why a finished check can't be messaged, with what it found for a new brief."""
        answer = record.summary or (job.answer if job is not None else None)
        notes = record.notes_written or (list(job.notes_written) if job is not None else [])
        title = record.draft_title or (job.draft_title if job is not None else None)
        parts = [f"The background check behind {record.task_id} already finished, so it can't take messages."]
        if answer:
            parts.append(f"Its answer: {_compact(answer, FINISHED_RESEARCH_ANSWER_CHARS)}")
        if notes:
            parts.append(f"KB notes written: {', '.join(notes)}.")
        if title:
            parts.append(f"Document drafted: {title!r}.")
        parts.append(
            "To follow up, delegate_task a new researcher with a brief that includes what it found"
            + (", with existing_note_path set to the note above." if notes else ".")
        )
        return " ".join(parts)

    # task_wait

    async def wait(self, task_id: str, *, timeout_s: float | None = None) -> dict[str, Any]:
        """Wait for one child again after a steer backgrounded it.

        A running `data` child whose latest inline wait timed out is not waited
        on again (no polling loops): the result says to end the turn, which
        parks reactively until the child finishes.

        Args:
            task_id: The child to wait on.
            timeout_s: How long a running `data` child may block (default 30,
                capped at 45); ignored for background code checks.

        Returns:
            The child's result once it finishes, or its current state with
            guidance when it can't be awaited inline.

        Raises:
            ToolError: No child with this task_id exists in this session.
        """
        record = self._record(task_id)
        if record is None:
            raise ToolError(f"No subagent with task_id {task_id!r} in this session.")
        if record.state in ("completed", "failed"):
            return self._child_result(record)
        if record.state == "cancelled":
            return {
                "task_id": record.task_id,
                "agent": record.agent,
                "title": record.title,
                "status": "cancelled",
                "note": "Cancelled; start a new one with delegate_task if you still need it.",
            }
        if record.agent == "data" and record.state == "running":
            if record.wait_timed_out:
                self._transcript.event("task_wait_refused", task_id=record.task_id, reason="timed_out")
                return {
                    "task_id": record.task_id,
                    "agent": record.agent,
                    "title": record.title,
                    "status": "running",
                    "refused": "polling",
                    "next": "end_turn",
                    "note": TASK_WAIT_POLL_REFUSAL,
                }
            return await self._await_child(record, timeout_s)
        # Researcher/audit children (or a not-yet-started child): minutes-long
        # work that must not block this turn — park reactively instead.
        out: dict[str, Any] = {
            "task_id": record.task_id,
            "agent": record.agent,
            "title": record.title,
            "status": record.work_state(self._queue),
            "note": (
                "Background code checks take minutes, so waiting here isn't useful. Write a "
                "short chat ack and END YOUR TURN — you will be woken with the verified result."
            ),
        }
        if record.research_job_id:
            out["research_job_id"] = record.research_job_id
        return out

    # task_cancel

    async def cancel(
        self,
        task_id: str | None = None,
        *,
        all: bool = False,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Stop one child, the sole live child, all live children, or a queue job id.

        Args:
            task_id: A child's task_id, or a cross-session `ResearchQueue` job id.
            all: When True, cancel every live child in this session.
            reason: Optional cancellation reason.

        Returns:
            The cancellation result for the model.
        """
        with self._lock:
            records = list(self._records)
        if all:
            targets = [r for r in records if r.state in ("queued", "running")]
            if not targets:
                return {"status": "not_found", "cancelled": False, "message": "No live subagents to cancel."}
        elif task_id is not None and str(task_id).strip():
            clean = str(task_id).strip()
            record = next((r for r in records if r.task_id == clean), None)
            if record is None:
                return await self._cancel_research_by_job_id(clean, reason)
            if record.state not in ("queued", "running"):
                return {
                    "status": "already_finished",
                    "cancelled": False,
                    "task_id": record.task_id,
                    "state": record.state,
                    "message": f"Subagent {record.task_id} already {record.state}.",
                }
            targets = [record]
        else:
            live = [r for r in records if r.state in ("queued", "running")]
            if not live:
                return {"status": "not_found", "cancelled": False, "message": "No live subagents to cancel."}
            if len(live) > 1:
                return {
                    "status": "ambiguous",
                    "cancelled": False,
                    "message": "Multiple live subagents; pass task_id or all=true.",
                    "tasks": [{"task_id": r.task_id, "agent": r.agent, "title": r.title} for r in live],
                }
            targets = [live[0]]
        cancelled_ids: list[str] = []
        for record in targets:
            if record.agent == "data":
                self._cancel_data_child(record, "the orchestrator cancelled this task")
                cancelled_ids.append(record.task_id)
            else:
                res = self._cancel_research_child(record, reason)
                if res:
                    cancelled_ids.append(record.task_id)
        if not cancelled_ids:
            return {
                "status": "forbidden",
                "cancelled": False,
                "message": "The background check could not be cancelled (check its status with task_status).",
            }
        return {
            "status": "cancelled",
            "cancelled": True,
            "count": len(cancelled_ids),
            "cancelled_tasks": cancelled_ids,
            "message": f"Cancelled {', '.join(cancelled_ids)}.",
        }

    async def _cancel_research_by_job_id(self, job_id: str, reason: str | None) -> dict[str, Any]:
        """Cancel a cross-session ResearchQueue job by its id (permissions apply)."""
        if self._cancel_research is None:
            return {"status": "disabled", "cancelled": False, "message": "Background tasks are disabled."}
        res = self._cancel_research(job_id, self._effective_ctx(), reason)
        return res

    def cancel_stuck_child(self, record: SubagentRecord, reason: str) -> None:
        """Cancel a live `data` child the orchestrator gave up waiting on.

        Args:
            record: The live data child.
            reason: Why it was stopped, for its transcript.
        """
        if record.agent == "data" and record.state in ("queued", "running"):
            self._cancel_data_child(record, reason)

    def _cancel_data_child(self, record: SubagentRecord, reason: str) -> None:
        """Cancel a data child's task and roll back its partial document edits.

        `reason` goes into the cancellation, so the child's interrupted tool calls
        say why in its transcript.
        """
        task = record.asyncio_task
        if task is not None and not task.done():
            __ = task.cancel(reason)
        record.state = "cancelled"
        record.delivered = True
        record.finished_at = time.monotonic()
        if self._doc is not None and record.doc_snapshot is not None and record.edit_token is not None:
            __ = self._doc.restore_if_token(record.doc_snapshot, record.edit_token)
        self._transcript.event(
            "subagent_cancel", task_id=record.task_id, agent="data", child_session_id=record.session_id,
            reason=reason,
        )
        self._wake()

    def _cancel_research_child(self, record: SubagentRecord, reason: str | None) -> bool:
        """Cancel (or unsubscribe from) a researcher/audit child's queue job."""
        if self._cancel_research is None or record.research_job_id is None:
            return False
        res = self._cancel_research(record.research_job_id, self._effective_ctx(), reason)
        if not res.get("cancelled"):
            return False
        record.state = "cancelled"
        record.delivered = True
        record.finished_at = time.monotonic()
        self._drop_subscription(record.research_job_id)
        self._transcript.event(
            "subagent_cancel", task_id=record.task_id, agent=record.agent,
            research_job_id=record.research_job_id, result=res,
        )
        self._wake()
        return True

    def _drop_subscription(self, job_id: str | None) -> None:
        """Remove this manager's subscriber entries from a job it no longer waits on."""
        if job_id is None or self._queue is None:
            return
        job = self._queue.get_job(job_id)
        if job is not None:
            job.subscribers[:] = [s for s in job.subscribers if not self._owns_subscriber(s)]
        __ = self._job_requesters.pop(job_id, None)

    def _owns_subscriber(self, subscriber: ResearchSubscriber) -> bool:
        """Whether one of this manager's subscriptions is the given subscriber."""
        return getattr(subscriber, "owner", None) is self

    # Reactive wakeup

    def live_records(self) -> list[SubagentRecord]:
        """The session's live (queued or running) children."""
        with self._lock:
            return [r for r in self._records if r.state in ("queued", "running")]

    def has_live_research_children(self) -> bool:
        """Whether a long-running researcher/audit child is still pending."""
        with self._lock:
            return any(r.agent in ("researcher", "audit") and r.state in ("queued", "running") for r in self._records)

    def has_new_completions(self) -> bool:
        """Whether a finished child is waiting to be delivered, without delivering it."""
        with self._lock:
            return any(
                r.state in ("completed", "failed", "cancelled") and not r.delivered for r in self._records
            )

    def drain_new_completions(self) -> list[SubagentRecord]:
        """Return finished children the model hasn't seen, marking them delivered."""
        with self._lock:
            fresh = [
                r for r in self._records
                if r.state in ("completed", "failed", "cancelled") and not r.delivered
            ]
            for record in fresh:
                record.delivered = True
            return fresh

    async def wait_for_event(self, timeout: float | None = None) -> Literal["wake", "steer", "timeout"]:
        """Suspend until a child finishes or the caller steers. Zero polling.

        Args:
            timeout: Seconds to wait at most, or None to wait without a limit.

        Returns:
            `"wake"` when a child finished (or the wake event fired), `"steer"`
            when the caller sent a new follow-up, `"timeout"` when `timeout`
            passed first. Children keep running either way.
        """
        if self._wake_event is None:
            self._wake_event = asyncio.Event()
        wake_task = asyncio.create_task(self._wake_event.wait(), name="ai-help-sub-wake")
        steer_task = (
            asyncio.create_task(self._session.wait_for_steer(), name="ai-help-sub-steer")
            if self._session is not None else None
        )
        try:
            pending = {wake_task, steer_task} if steer_task is not None else {wake_task}
            done, _pending = await asyncio.wait(
                pending, timeout=None if timeout is None else max(0.0, timeout),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (wake_task, steer_task):
                if task is not None and not task.done():
                    __ = task.cancel()
            __ = await asyncio.gather(*(t for t in (wake_task, steer_task) if t is not None), return_exceptions=True)
        if self._wake_event.is_set():
            self._wake_event.clear()
            return "wake"
        if not done and not (self._session is not None and self._session.has_pending_steer()):
            return "timeout"
        return "steer"

    def children_summary(self) -> tuple[str, ...]:
        """Compact live-children lines for the session router."""
        now = time.monotonic()
        with self._lock:
            out: list[str] = []
            for record in self._records:
                if record.state not in ("queued", "running"):
                    continue
                state_word = record.work_state(self._queue)
                if state_word not in ("queued", "running"):
                    state_word = record.state
                out.append(f"{record.task_id} [{record.agent}]: {record.title} ({state_word} {record.elapsed_s(now):.0f}s)")
            return tuple(out)

    def digest_entries(self) -> list[dict[str, Any]]:
        """Subagent entries for the session digest, with every run's answer.

        Each answer is capped at `DIGEST_RUN_ANSWER_CHARS`, and all answers together
        at `DIGEST_TOTAL_ANSWER_CHARS`, trimming the oldest runs first.
        `child_session_id` links to the child's own transcript (a researcher/audit
        child's is the job session, which has its own digest). `private_data` marks
        a child that read the caller's private data.
        """
        with self._lock:
            entries: list[dict[str, Any]] = []
            for r in self._records:
                # A child from an earlier turn only shows the runs made in this one.
                if r.seeded and len(r.runs) <= r.seed_runs:
                    continue
                runs = [
                    {
                        **run,
                        "question": _cap(run.get("question"), DIGEST_TASK_CHARS),
                        "answer": _cap(run.get("answer"), DIGEST_RUN_ANSWER_CHARS),
                    }
                    for run in r.runs[r.seed_runs:]
                ]
                entry: dict[str, Any] = {
                    "task_id": r.task_id,
                    "agent": r.agent,
                    "title": r.title,
                    "state": r.state,
                    "summary": _compact(r.summary, DIGEST_SUMMARY_CHARS),
                    "notes_written": list(r.notes_written),
                    "task": _compact(r.task, DIGEST_TASK_CHARS),
                    "town": r.town,
                    "target_user": r.target_user,
                    "child_session_id": r.session_id,
                    "finished_at": runs[-1]["finished_at"] if runs else None,
                    "runs": runs,
                }
                if r.used_private_data:
                    entry["private_data"] = True
                entries.append(entry)
        _trim_digest_answers(entries, DIGEST_TOTAL_ANSWER_CHARS)
        return entries

    def seed(self, states: list[dict[str, Any]]) -> None:
        """Restore the `data` children of an earlier turn of a resumed thread.

        They come back completed and delivered with their saved conversations, so
        `task_message` can resume them with everything they already looked up.
        They don't count toward this turn's subagent cap, and new children
        continue their task ids.

        Args:
            states: Saved children from `data_states`.
        """
        with self._lock:
            for state in states:
                try:
                    task_id = str(state["task_id"])
                    messages = state.get("messages")
                    if not isinstance(messages, list) or not messages:
                        continue
                    runs = [dict(run) for run in state.get("runs") or [] if isinstance(run, dict)]
                    record = SubagentRecord(
                        task_id=task_id,
                        agent="data",
                        title=str(state.get("title") or ""),
                        task=str(state.get("task") or ""),
                        state="completed",
                        summary=state.get("summary"),
                        delivered=True,
                        messages=messages,
                        follow_up_count=int(state.get("follow_up_count") or 0),
                        runs=runs,
                        used_private_data=bool(state.get("used_private_data")),
                        town=state.get("town"),
                        target_user=state.get("target_user"),
                        seeded=True,
                        seed_runs=len(runs),
                        session_id=state.get("session_id") or (runs[-1].get("session_id") if runs else None),
                    )
                except (KeyError, TypeError, ValueError):
                    logger.warning("Skipping a saved data child that can't be restored", exc_info=True)
                    continue
                new_context = getattr(self._data_agent, "new_context", None)
                if callable(new_context):
                    record.context = new_context()
                    record.context.load_state(state.get("context"))
                self._records.append(record)
                match = re.fullmatch(r"t(\d+)", task_id)
                if match:
                    self._next_id = max(self._next_id, int(match.group(1)) + 1)

    def data_states(self) -> list[dict[str, Any]]:
        """The completed `data` children worth keeping for a later turn (JSON-safe).

        Returns:
            One dict per child: its brief, conversation, runs, and tracker counters.
        """
        with self._lock:
            out: list[dict[str, Any]] = []
            for r in self._records:
                if r.agent != "data" or r.state != "completed" or not r.messages:
                    continue
                out.append({
                    "task_id": r.task_id,
                    "title": r.title,
                    "task": r.task,
                    "summary": r.summary,
                    "messages": r.messages,
                    "runs": r.runs,
                    "follow_up_count": r.follow_up_count,
                    "session_id": r.session_id,
                    "used_private_data": r.used_private_data,
                    "town": r.town,
                    "target_user": r.target_user,
                    "context": r.context.to_state() if r.context is not None else None,
                })
            return out

    def primary_research_ticket(self) -> ResearchTicket | None:
        """The first researcher/audit ticket queued in this session, if any."""
        return self.first_ticket

    async def close(self) -> None:
        """End the session: stop data children; let research children fall back.

        Data children are session-scoped, so they are cancelled (with document
        rollback). Researcher/audit children keep running in the queue; since this
        manager is no longer alive, the queue posts their answers directly to
        chat when they finish.
        """
        with self._lock:
            self._closed = True
            records = list(self._records)
        tasks: list[asyncio.Task[str]] = []
        for record in records:
            if record.agent != "data":
                continue
            if record.state == "running":
                self._cancel_data_child(record, "the ask ended before this task finished")
            task = record.asyncio_task
            if task is not None and not task.done():
                tasks.append(task)
        if tasks:
            __ = await asyncio.gather(*tasks, return_exceptions=True)


def make_subagent_tools(manager: SubagentManager) -> list[Tool]:
    """Build the delegation tools for one orchestrator session.

    Args:
        manager: The session-scoped subagent manager.

    Returns:
        The five delegation tools (`delegate_task`, `task_status`,
        `task_message`, `task_wait`, `task_cancel`) with fixed, KV-cache-stable
        schemas.
    """
    string = {"type": "string"}

    async def delegate_task(
        agent: str,
        task: str,
        title: str | None = None,
        mode: str = "async",
        timeout_s: float | None = None,
        town: str | None = None,
        target_user: str | None = None,
        existing_note_path: str | None = None,
        suspected_issue: str | None = None,
    ) -> Any:
        return await manager.delegate(
            agent=agent, title=title, task=task, mode=mode, timeout_s=timeout_s,
            town=town, target_user=target_user,
            existing_note_path=existing_note_path, suspected_issue=suspected_issue,
        )

    async def task_status(task_id: str | None = None) -> Any:
        return await manager.status(task_id)

    async def task_message(task_id: str, message: str, mode: str = "async", timeout_s: float | None = None) -> Any:
        return await manager.message(task_id, message, mode=mode, timeout_s=timeout_s)

    async def task_wait(task_id: str, timeout_s: float | None = None) -> Any:
        return await manager.wait(task_id, timeout_s=timeout_s)

    async def task_cancel(task_id: str | None = None, all: bool = False, reason: str | None = None) -> Any:
        return await manager.cancel(task_id, all=all, reason=reason)

    return [
        Tool(
            "delegate_task",
            "Start a specialist subagent with a self-contained task brief. agent='data': fast live "
            "lookups (towns, boosts, players, characters, items, marketplace, highscores, credits; "
            "pass town/target_user when the question names them; it can edit the shared document). "
            "agent='researcher': background code verification of a game/bot mechanic (use on KB miss, "
            "stale note, or 'check the code') — it ALSO has the same read-only live-data tools as "
            "'data', so delegate straight to it (passing town/target_user) when the question needs "
            "BOTH a player's/town's live state AND code mechanics that aren't verified yet; two "
            "viewers asking about their own live state are never merged into one answer. "
            "agent='audit': fact-check an existing note when someone reports it wrong (pass "
            "suspected_issue and existing_note_path). mode='async' (default) "
            "returns at once — keep working or end your turn and you'll be woken with the result; "
            "mode='wait' (data only) blocks up to timeout_s (max 45s). Either interruption "
            "backgrounds the child, NOT cancelled. After a caller steer: acknowledge it, then "
            "task_wait for the child again (or task_message/task_cancel it). After a TIMEOUT: "
            "don't wait again — END YOUR TURN; parking is free and wakes you with the result.",
            {"type": "object", "properties": {
                "agent": {"type": "string", "enum": ["data", "researcher", "audit"]},
                "title": {"type": "string", "description": "Short 3-8 word label for this task (derived from task if omitted)."},
                "task": {"type": "string", "description": "Self-contained instructions for the child agent."},
                "mode": {
                    "type": "string",
                    "enum": ["async", "wait"],
                    "description": "Default 'async'. Use 'wait' only when this turn immediately needs a quick 'data' result.",
                },
                "timeout_s": {"type": "number", "description": "Mode 'wait' only, max 45s. Steer or timeout backgrounds the child without cancelling it."},
                "town": {"type": "string", "description": "Optional target town name ('data', or 'researcher'/'audit' briefs about that town's live state)."},
                "target_user": {"type": "string", "description": "Optional target player login ('data', or 'researcher'/'audit' briefs about that player's live state)."},
                "existing_note_path": {"type": "string", "description": "Optional KB note path to update/audit (for 'researcher'/'audit')."},
                "suspected_issue": {"type": "string", "description": "Optional reported inaccuracy hint (for 'audit')."},
            }, "required": ["agent", "title", "task"]},
            delegate_task,
        ),
        Tool(
            "task_status",
            "Inspect one subagent by task_id, or omit task_id to list this session's subagents (plus "
            "other pending background tasks). Reading a completed child's summary marks it delivered. "
            "Never poll running tasks in a loop — continue other work or end your turn to wait for the "
            "completion wakeup.",
            {"type": "object", "properties": {"task_id": string}},
            task_status,
        ),
        Tool(
            "task_message",
            "Send a follow-up or steering update to a subagent: running children read it on their next "
            "step; completed 'data' children resume their saved conversation (max 2 follow-ups each); "
            "queued background checks append it to their brief. mode='wait' (data only) steers a "
            "running child and then waits inline for its result up to timeout_s (max 45s), or waits "
            "for a resumed child; if a caller steer or the timeout interrupts the wait, the child is "
            "backgrounded, NOT cancelled — after a steer, acknowledge it and task_wait for it "
            "again; after a timeout, END YOUR TURN to be woken with its result.",
            {"type": "object", "properties": {
                "task_id": string,
                "message": string,
                "mode": {
                    "type": "string",
                    "enum": ["async", "wait"],
                    "description": "Default 'async'. 'wait' blocks briefly for a running or resumed 'data' child's answer.",
                },
                "timeout_s": {"type": "number", "description": "Mode 'wait' only, max 45s."},
            }, "required": ["task_id", "message"]},
            task_message,
        ),
        Tool(
            "task_wait",
            "Wait again for one 'data' child that a caller STEER backgrounded (mode='wait' on "
            "delegate_task/task_message). Blocks up to timeout_s (max 45s). Never use it to poll: "
            "once a wait on a child has timed out, task_wait refuses to wait again — END YOUR TURN "
            "instead; parking is free and wakes you the moment the child finishes. A finished "
            "child returns its result at once (marks it delivered, so no duplicate completion "
            "notice); researcher/audit children can't be waited on inline — end your turn to be "
            "woken with their result.",
            {"type": "object", "properties": {
                "task_id": string,
                "timeout_s": {"type": "number", "description": "Max 45s. A steer or timeout backgrounds the child without cancelling it; after a timeout, end your turn."},
            }, "required": ["task_id"]},
            task_wait,
        ),
        Tool(
            "task_cancel",
            "Stop a subagent: pass its task_id, omit task_id to cancel the sole live one, pass "
            "all=true for every live one, or pass a background job id from other_pending_tasks. "
            "You can cancel your own tasks; moderators can cancel any.",
            {"type": "object", "properties": {
                "task_id": string,
                "all": {"type": "boolean", "description": "Cancel every live subagent in this session."},
                "reason": string,
            }},
            task_cancel,
        ),
    ]
