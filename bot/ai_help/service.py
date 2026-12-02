"""`AiHelpService`: builds the AI help pieces from settings and runs their background work.

Loops: `start()` runs on the main loop, which then owns the research worker, the
source sync loop and every KB write that comes from them. `!ask` runs on whichever
twitchAPI loop delivered the command; it calls the model there (through that loop's
HTTP session) and only hands research jobs to the main loop. `!aisync` runs its sync
on the main loop through `run_on_main()`.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Coroutine, TypeVar

from bot.ai_help.client import AiClientError, AiUnavailableError, CircuitBreaker, OpenCodeGoClient, QuotaExceededError
from bot.ai_help.data_agent import DataAgent
from bot.ai_help.history import ChatHistory, should_record
from bot.ai_help.invalidator import InvalidationResult, Invalidator
from bot.ai_help.kb import KBStore
from bot.ai_help.memory import MemoryStore
from bot.ai_help.orchestrator import Orchestrator
from bot.ai_help.researcher import CodeResearcher, ResearchQueue
from bot.ai_help.sandbox import SourceSandbox
from bot.ai_help.sanitize import reply_budget, sanitize, split_for_chat
from bot.ai_help.sync import SourceRepoConfig, SourceSyncer, SyncResult
from bot.ai_help.transcript import Transcript, cleanup_transcripts
from bot.ai_help.types import AskContext, Requester, ResearchTicket
from bot.ai_help.wiki import AsyncWikiFetcher, WikiRefresher, WikiRefreshResult, WikiStore
from bot.config import Settings
from utils.utils import upload_to_bin

if TYPE_CHECKING:
    from bot.commands.global_context import GlobalContext

logger = logging.getLogger(__name__)

T = TypeVar("T")

SYNC_TICK_SECONDS = 60
CLEANUP_INTERVAL_SECONDS = 6 * 3600
COOLDOWN_REPLY = "AI help is on a short break (usage limit). Try again in a few minutes."
ERROR_REPLY = "Sorry, I couldn't answer that right now."
TIMEOUT_REPLY = "Sorry, that took too long. Try a simpler question."
DEFERRED_REPLY = "This is taking a bit longer than usual — still looking into it, I'll reply as soon as I have the answer."
RESEARCH_DEFAULT_REPLY = "I don't have up-to-date notes on that, so I'm checking the game code. I'll ping you shortly."


class SlidingWindowLimiter:
    """At most `rate` hits per `per` seconds per key. Safe across threads."""

    def __init__(self, rate: int, per: float, clock: Callable[[], float] = time.monotonic):
        self.rate = rate
        self.per = per
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> float:
        """Records a hit. Returns 0 if allowed, else seconds until the next one is."""
        with self._lock:
            now = self.clock()
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.per:
                hits.popleft()
            if len(hits) >= self.rate:
                return self.per - (now - hits[0])
            hits.append(now)
            return 0.0


@dataclass
class AskOutcome:
    """The result of one `!ask`: what to post (sanitized), if anything."""

    reply: str | None
    reason: str = "answered"
    research: ResearchTicket | None = None
    paste_url: str | None = None
    session_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    replies: tuple[str, ...] = ()
    preliminary_reply: str | None = None
    deferred_reply: str | None = None

    def messages(self) -> tuple[str, ...]:
        """The 1-2 sanitized chat messages to post (empty if staying quiet)."""
        if self.replies:
            return self.replies
        return (self.reply,) if self.reply else ()


class AiHelpService:
    """Everything behind `!ask`, `!aisync` and `!aistatus`.

    Args:
        settings: The bot settings.
        global_context: For the town manager, RavenNest and Twitch chat.
        channelbot_root: This repo's folder, for the allowlisted docs.
        client: Overrides the OpenCode Go client (tests).
        syncer: Overrides the source syncer (tests).
    """

    def __init__(
        self,
        settings: Settings,
        global_context: GlobalContext,
        *,
        channelbot_root: str | Path | None = None,
        client: OpenCodeGoClient | None = None,
        syncer: SourceSyncer | None = None,
        memory: MemoryStore | None = None,
        wiki_fetcher: AsyncWikiFetcher | None = None,
    ):
        self.settings = settings
        self.global_context = global_context
        self.loop: asyncio.AbstractEventLoop | None = None
        self.breaker = CircuitBreaker()
        self._tasks: list[asyncio.Task] = []
        self._sync_lock: asyncio.Lock | None = None
        self.last_sync_report: list[str] = []

        s = settings
        self.client = client or (
            OpenCodeGoClient(s.opencode_go_api_key, s.opencode_go_base_url, s.ai_help_user_agent, breaker=self.breaker)
            if s.opencode_go_api_key else None
        )
        if self.client is not None:
            self.breaker = self.client.breaker
        self.transcripts_dir = s.ai_help_transcripts_dir or None
        self.kb = KBStore(s.ai_help_kb_dir, auto_push=s.ai_help_kb_auto_push) if s.ai_help_kb_dir else None
        self.wiki: WikiStore | None = None
        self.wiki_refresher: WikiRefresher | None = None
        if s.ai_help_wiki_enabled and self.kb is not None:
            self.wiki = WikiStore(self.kb.wiki_dir, kb=self.kb)
            self.wiki_refresher = WikiRefresher(
                self.kb,
                self.wiki,
                base_url=s.ai_help_wiki_base_url,
                user_agent=s.ai_help_user_agent,
                interval_minutes=s.ai_help_wiki_sync_interval_minutes,
                fetcher=wiki_fetcher,
            )
        self.sandbox = SourceSandbox.from_paths(
            ravenfall_legacy=s.ai_help_ravenfall_legacy_dir or None,
            ravennest=s.ai_help_ravennest_dir or None,
            ravenbot=s.ai_help_ravenbot_dir or None,
            channelbot=channelbot_root or Path.cwd(),
        )
        self.syncer = syncer or SourceSyncer([
            SourceRepoConfig("ravenfall_legacy", s.ai_help_ravenfall_legacy_dir, s.ai_help_ravenfall_legacy_repo,
                             "release_tag", s.ai_help_legacy_sync_interval_minutes),
            SourceRepoConfig("ravennest", s.ai_help_ravennest_dir, s.ai_help_ravennest_repo,
                             "branch", s.ai_help_ravennest_sync_interval_minutes),
            SourceRepoConfig("ravenbot", s.ai_help_ravenbot_dir, s.ai_help_ravenbot_repo,
                             "branch", s.ai_help_ravenbot_sync_interval_minutes),
        ])
        self.user_limiter = SlidingWindowLimiter(s.ai_help_user_rate_limit, s.ai_help_user_rate_window_seconds)
        self.channel_limiter = SlidingWindowLimiter(s.ai_help_channel_rate_limit, s.ai_help_channel_rate_window_seconds)
        self.history = ChatHistory(s.ai_help_history_max_messages, s.ai_help_history_max_age_seconds)
        self.memory = memory if memory is not None else MemoryStore()

        self.data_agent = (
            DataAgent(self.client, s.ai_help_data_model or s.ai_help_orchestrator_model, global_context,
                      item_values_path=s.item_values_path, kb=self.kb)
            if self.client is not None else None
        )
        self.researcher: CodeResearcher | None = None
        self.research_queue: ResearchQueue | None = None
        if self.client is not None and self.kb is not None and s.ai_help_researcher_model:
            self.researcher = CodeResearcher(
                self.client, s.ai_help_researcher_model, self.kb, self.sandbox,
                versions=self.syncer.stamps, paste=self.paste, memory=self.memory, wiki=self.wiki,
                max_steps=s.ai_help_researcher_max_steps, timeout=s.ai_help_researcher_timeout_seconds,
                transcripts_dir=self.transcripts_dir,
            )
            self.research_queue = ResearchQueue(
                self.researcher.run,
                user_cooldown_s=s.ai_help_deep_user_cooldown_seconds,
                hourly_limit=s.ai_help_deep_hourly_limit,
                daily_limit=s.ai_help_deep_daily_limit,
                max_queue_depth=s.ai_help_max_queue_depth,
                max_concurrency=s.ai_help_researcher_concurrency,
            )
        self.orchestrator = (
            Orchestrator(
                self.client, s.ai_help_orchestrator_model, self.kb,
                data_agent=self.data_agent,
                research=self.submit_research if self.research_queue is not None else None,
                audit=self.submit_audit if self.research_queue is not None else None,
                memory=self.memory,
                wiki=self.wiki,
                paste=self.paste,
                preliminary_delay=s.ai_help_preliminary_delay_seconds,
            )
            if self.client is not None and self.kb is not None and s.ai_help_orchestrator_model else None
        )
        self.invalidator = (
            Invalidator(self.kb, self.syncer, self.client, s.ai_help_invalidator_model,
                        transcripts_dir=self.transcripts_dir)
            if self.kb is not None else None
        )

    # State

    @property
    def configured(self) -> bool:
        """Whether `!ask` can answer: enabled, with a key, a model and a KB."""
        return bool(self.settings.ai_help_enabled and self.orchestrator is not None)

    def missing_config(self) -> list[str]:
        """The settings `!ask` still needs."""
        s = self.settings
        missing = []
        if not s.ai_help_enabled:
            missing.append("AI_HELP_ENABLED")
        if not s.opencode_go_api_key:
            missing.append("OPENCODE_GO_API_KEY")
        if not s.ai_help_orchestrator_model:
            missing.append("AI_HELP_ORCHESTRATOR_MODEL")
        if not s.ai_help_kb_dir:
            missing.append("AI_HELP_KB_DIR")
        return missing

    # Lifecycle

    async def start(self) -> None:
        """Sets up the KB and starts the background work on the running (main) loop."""
        self.loop = asyncio.get_running_loop()
        self._sync_lock = asyncio.Lock()
        if not self.settings.ai_help_enabled:
            return
        if self.kb is not None:
            try:
                await self.kb.ensure_repo()
            except Exception:
                logger.error("Couldn't set up the AI help KB at %s", self.kb.root, exc_info=True)
        if self.wiki is not None:
            try:
                __ = await self.wiki.reload()
            except Exception:
                logger.error("Couldn't load the Ravenfall wiki snapshot", exc_info=True)
        if self.research_queue is not None:
            self.research_queue.start()
        self._tasks.append(asyncio.create_task(self._background(), name="ai-help-background"))
        updater = getattr(self.global_context.ravenfall_manager, "game_updater", None)
        if updater is not None and hasattr(updater, "add_on_updated"):
            updater.add_on_updated(self._on_game_updated)

    async def stop(self) -> None:
        updater = getattr(self.global_context.ravenfall_manager, "game_updater", None)
        if updater is not None and hasattr(updater, "remove_on_updated"):
            updater.remove_on_updated(self._on_game_updated)
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks.clear()
        if self.research_queue is not None:
            await self.research_queue.stop()

    def _on_game_updated(self, version: str) -> None:
        """Schedule a source sync for game repos after `RFGameUpdater` installs a release.

        Args:
            version: The newly installed Ravenfall version string.
        """
        targets = [name for name in ("ravenfall_legacy", "ravenbot") if name in self.syncer.names()]
        if not targets:
            return
        loop = self.loop
        if loop is None or loop.is_closed():
            return

        async def _run() -> None:
            try:
                logger.info("Game updated to %s; syncing AI help sources: %s", version, ", ".join(targets))
                __ = await self.sync_and_invalidate(targets)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("Post-update AI help source sync failed for %s", version, exc_info=True)

        def _schedule() -> None:
            task = asyncio.create_task(_run(), name=f"ai-help-post-update-{version}")
            self._tasks.append(task)
            task.add_done_callback(lambda t: self._tasks.remove(t) if t in self._tasks else None)

        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            _schedule()
        else:
            __ = loop.call_soon_threadsafe(_schedule)

    async def _background(self) -> None:
        last_cleanup = 0.0
        while True:
            try:
                if self.transcripts_dir and time.monotonic() - last_cleanup >= CLEANUP_INTERVAL_SECONDS:
                    last_cleanup = time.monotonic()
                    __ = await asyncio.to_thread(
                        cleanup_transcripts, self.transcripts_dir, self.settings.ai_help_transcript_retention_days,
                    )
                try:
                    __ = await self.memory.prune_expired()
                except Exception:
                    logger.warning("Couldn't prune expired AI help memories", exc_info=True)
                due = self.syncer.due()
                if due:
                    __ = await self.sync_and_invalidate(due)
                if self.wiki_refresher is not None and self.wiki_refresher.due():
                    __ = await self.wiki_refresher.refresh()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("AI help background pass failed", exc_info=True)
            await asyncio.sleep(SYNC_TICK_SECONDS)

    async def run_on_main(self, coro: Coroutine[Any, Any, T]) -> T:
        """Runs a coroutine on the main loop and waits for it from any loop."""
        loop = self.loop
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if loop is None or loop is current or loop.is_closed():
            return await coro
        future: Future[T] = asyncio.run_coroutine_threadsafe(coro, loop)
        return await asyncio.wrap_future(future)

    # Sync and invalidation

    async def sync_and_invalidate(self, names: list[str] | None = None) -> list[tuple[SyncResult, InvalidationResult | None]]:
        """Syncs repos (all if None) and flags stale notes for those that moved. Main loop only."""
        assert self._sync_lock is not None, "start() first"
        names = names or self.syncer.names()
        out: list[tuple[SyncResult, InvalidationResult | None]] = []
        async with self._sync_lock:
            for name in names:
                result = await self.syncer.sync(name)
                inval = None
                if result.changed and self.invalidator is not None:
                    inval = await self.invalidator.run(result)
                out.append((result, inval))
        self.last_sync_report = [r.describe() for r, _ in out]
        return out

    async def force_sync(self, repo: str | None = None) -> list[tuple[SyncResult, InvalidationResult | None]]:
        """`!aisync`: syncs now, from any loop."""
        names = [repo] if repo else None
        return await self.run_on_main(self.sync_and_invalidate(names))

    async def refresh_wiki(self) -> WikiRefreshResult:
        """`!aisync wiki`: refreshes the wiki mirror on the main loop, from any loop."""
        if self.wiki_refresher is None:
            return WikiRefreshResult(error="wiki sync is not enabled")
        return await self.run_on_main(self.wiki_refresher.refresh())

    # Helpers for agents

    async def paste(self, title: str, content: str, markdown: bool = True) -> str | None:
        """Uploads a paste through the configured pastebin."""
        return await upload_to_bin(content, markdown=markdown, title=title)

    def _sender(self, ctx: AskContext) -> Callable[[str], Awaitable[None]]:
        sent_first = False

        async def send(text: str) -> None:
            nonlocal sent_first
            chat = self.global_context.twitch_chat
            if chat is None:
                logger.warning("No Twitch chat to post the research answer in %s", ctx.channel_name)
                return
            reply_id = ctx.message_id if not sent_first else None
            sent_first = True
            await chat.send_message(ctx.channel_name, text, reply_id=reply_id)
            self.record_bot_reply(ctx, text)

        return send

    def submit_research(
        self,
        topic: str,
        reason: str,
        existing_note_path: str | None,
        ctx: AskContext,
        question: str,
        parent_session_id: str,
    ) -> ResearchTicket:
        """Queues deep research for the orchestrator's tool. Safe from any loop."""
        if self.research_queue is None:
            return ResearchTicket("disabled")
        requester = Requester(ctx, question, self._sender(ctx), parent_session_id)
        return self.research_queue.submit(topic, reason, existing_note_path, requester)

    def submit_audit(
        self,
        topic: str,
        suspected_issue: str,
        existing_note_path: str | None,
        ctx: AskContext,
        question: str,
        parent_session_id: str,
        *,
        bypass_user_cooldown: bool = False,
    ) -> ResearchTicket:
        """Queues a knowledge audit job against the source code. Safe from any loop."""
        if self.research_queue is None:
            return ResearchTicket("disabled")
        requester = Requester(ctx, question, self._sender(ctx), parent_session_id)
        return self.research_queue.submit(
            topic,
            "knowledge audit",
            existing_note_path,
            requester,
            mode="audit",
            suspected_issue=suspected_issue,
            bypass_user_cooldown=bypass_user_cooldown,
        )

    # Chat history

    def record_chat_message(
        self,
        channel_id: str,
        author: str,
        author_id: str | None,
        text: str,
        message_id: str | None = None,
        *,
        bot_user_id: str | None = None,
    ) -> bool:
        """Remembers an incoming chat message for `!ask` follow-ups, unless it's noise.

        Args:
            channel_id: The channel it was said in.
            author: The sender's login.
            author_id: The sender's user id.
            text: The message text.
            message_id: The Twitch message id.
            bot_user_id: The receiving bot account's id, also skipped.

        Returns:
            True if it was recorded.
        """
        if not self.history.enabled:
            return False
        s = self.settings
        ignored = {str(i) for i in (s.ravenbot_user_id, s.bot_user_id, bot_user_id) if i}
        if not should_record(text, author_id, prefix=s.bot_command_prefix, ignored_user_ids=ignored):
            return False
        return self.history.add(channel_id, author, text, message_id=message_id) is not None

    def record_bot_reply(self, ctx: AskContext, text: str) -> None:
        """Remembers one of the helper's own replies to `ctx.caller_username`."""
        __ = self.history.add(ctx.channel_id, "bot", text, reply_to=ctx.caller_username, is_bot=True)

    # !ask

    def check_rate_limits(self, ctx: AskContext) -> tuple[str, float] | None:
        """("user"|"channel", retry seconds) if the ask is over a limit, else None. Counts the ask."""
        wait = self.user_limiter.hit(ctx.caller_user_id or ctx.caller_username)
        if wait > 0:
            return "user", wait
        wait = self.channel_limiter.hit(ctx.channel_id or ctx.channel_name)
        if wait > 0:
            return "channel", wait
        return None

    async def ask(
        self,
        ctx: AskContext,
        question: str,
        *,
        on_preliminary: Callable[[str], Awaitable[None]] | None = None,
        on_deferred: Callable[[str], Awaitable[None]] | None = None,
    ) -> AskOutcome:
        """Answers one `!ask`. Rate limits and bans are checked by the caller first.

        Args:
            ctx: Trusted facts about who asked and where.
            question: The chatter's question.
            on_preliminary: Optional callback invoked with a sanitized preliminary
                reply if the orchestrator is still working past the delay threshold.
            on_deferred: Optional callback invoked with a sanitized defer notice if
                the orchestrator is still working past `ai_help_frontend_timeout_seconds`,
                allowing the ask to continue up to `ai_help_deferred_timeout_seconds`.

        Returns:
            The sanitized reply (or None to stay quiet) and what happened.
        """
        if self.orchestrator is None:
            return AskOutcome(None, "not_configured")
        budget = reply_budget(ctx.caller_username)
        if self.breaker.retry_after() > 0:
            return AskOutcome(sanitize(COOLDOWN_REPLY, budget), "circuit_open")
        history = self.history.snapshot(ctx.channel_id, exclude_message_id=ctx.message_id)
        transcript = Transcript(
            self.transcripts_dir, "ask",
            channel=ctx.channel_name, caller=ctx.caller_username, caller_role=ctx.caller_role,
            question=question, history_count=len(history),
            models={"orchestrator": self.settings.ai_help_orchestrator_model,
                    "data": self.settings.ai_help_data_model or self.settings.ai_help_orchestrator_model},
        )
        reply: str | None = None
        outcome = AskOutcome(None, "answered", session_id=transcript.session_id)

        prelim_callback: Callable[[str], Awaitable[None]] | None = None
        if on_preliminary is not None:
            async def _prelim_callback(text: str) -> None:
                outcome.preliminary_reply = text
                await on_preliminary(text)

            prelim_callback = _prelim_callback

        soft_timeout = float(self.settings.ai_help_frontend_timeout_seconds)
        hard_timeout = float(self.settings.ai_help_deferred_timeout_seconds)
        can_defer = on_deferred is not None and soft_timeout > 0 and hard_timeout > soft_timeout
        effective_timeout = hard_timeout if can_defer else soft_timeout
        ask_done = False
        sending_defer = False
        defer_task: asyncio.Task[None] | None = None

        async def _send_deferred() -> None:
            nonlocal sending_defer
            try:
                await asyncio.sleep(soft_timeout)
                if ask_done:
                    return
                notice = sanitize(DEFERRED_REPLY, budget)
                if not notice or ask_done:
                    return
                sending_defer = True
                outcome.deferred_reply = notice
                transcript.event("deferred", after_s=soft_timeout, text=notice)
                await transcript.flush()
                assert on_deferred is not None
                await on_deferred(notice)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Deferred reply notice failed: %r", exc)
                transcript.event("deferred_reply_error", error=repr(exc))

        if can_defer:
            defer_task = asyncio.create_task(_send_deferred(), name="ai-help-deferred")

        try:
            async with asyncio.timeout(effective_timeout):
                result = await self.orchestrator.ask(
                    ctx,
                    question,
                    transcript,
                    history=history,
                    on_preliminary=prelim_callback,
                    preliminary_delay=self.settings.ai_help_preliminary_delay_seconds,
                )
            outcome.research = result.research
            outcome.paste_url = result.paste_url
            if result.preliminary_reply is not None:
                outcome.preliminary_reply = result.preliminary_reply
            text = result.reply.strip()
            if not text and result.research is not None and result.research.status in ("queued", "already_in_progress"):
                text = RESEARCH_DEFAULT_REPLY
            if result.paste_url and result.paste_url not in text:
                text = f"{text} {result.paste_url}".strip()
            parts = split_for_chat(text or ERROR_REPLY, budget, max_parts=2)
            if parts is None:
                parts = [sanitize(text or ERROR_REPLY, budget)]
            outcome.replies = tuple(p for p in parts if p)
            reply = " ".join(outcome.replies) if outcome.replies else None
        except (AiUnavailableError, QuotaExceededError) as e:
            transcript.error(repr(e))
            outcome.reason = "quota"
            reply = sanitize(COOLDOWN_REPLY, budget)
        except TimeoutError:
            transcript.error("timeout")
            outcome.reason = "timeout"
            reply = sanitize(TIMEOUT_REPLY, budget)
        except AiClientError as e:
            transcript.error(repr(e))
            outcome.reason = "error"
            reply = sanitize(ERROR_REPLY, budget)
        except Exception as e:
            logger.error("!ask failed", exc_info=True)
            transcript.error(repr(e))
            outcome.reason = "error"
            reply = sanitize(ERROR_REPLY, budget)
        finally:
            ask_done = True
            if defer_task is not None and not defer_task.done():
                if sending_defer:
                    try:
                        await asyncio.wait_for(defer_task, timeout=5.0)
                    except (asyncio.CancelledError, TimeoutError, Exception):
                        __ = defer_task.cancel()
                else:
                    __ = defer_task.cancel()
                    try:
                        await defer_task
                    except asyncio.CancelledError:
                        pass
            await transcript.close(reply)
        if not outcome.replies and reply:
            outcome.replies = (reply,)
        outcome.reply = reply
        if reply and outcome.reason == "answered":
            self.record_bot_reply(ctx, reply)
        return outcome

    # !aistatus

    async def status(self) -> dict[str, Any]:
        """Source versions, wiki status, research jobs and budget."""
        versions = await self.syncer.state()
        wiki_status = await self.wiki_refresher.status() if self.wiki_refresher is not None else None
        research = self.research_queue.snapshot() if self.research_queue is not None else None
        return {
            "configured": self.configured,
            "missing": self.missing_config(),
            "versions": versions,
            "wiki": wiki_status,
            "research": research,
            "cooldown_s": int(self.breaker.retry_after()),
        }
