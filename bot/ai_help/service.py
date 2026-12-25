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
from collections import OrderedDict, deque
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Coroutine, TypeVar

from bot.ai_help.chat_transcript import (
    STEERING_REPLY,
    THINKING_REPLY,
    ChatTranscriptIndex,
    LiveJob,
    LiveRequester,
    LiveState,
    sessions_hint,
)
from bot.ai_help.client import (
    AiClientError,
    AiUnavailableError,
    CircuitBreaker,
    OpenCodeClient,
    QuotaExceededError,
    StreamPolicy,
)
from bot.ai_help.chatlog import (
    DEFAULT_MAX_CHARS,
    DEFAULT_MAX_DAYS,
    DEFAULT_MAX_LINES,
    DEFAULT_RETENTION_HOURS,
    DEFAULT_SOURCES,
    ChatLogBuffer,
    ChatLogEntry,
    ChatLogReader,
    ChatLogStore,
    ChatMirror,
    PRUNE_INTERVAL_SECONDS,
    WRITER_TICK_SECONDS,
    normalize_timestamp,
)
from bot import sitepush
from bot.ai_help.data_agent import DataAgent
from bot.ai_help.help_store import BotHelpStore
from bot.ai_help.invalidator import InvalidationResult, Invalidator
from bot.ai_help.doc_store import DocumentStore
from bot.ai_help.history_pages import HistoryStore
from bot.ai_help.memory_pages import MemoryPages
from bot.ai_help.document import DocumentPublication
from bot.ai_help.kb import KBStore
from bot.ai_help.memory import GLOBAL_SCOPE, MemoryStore
from bot.ai_help.user_prefs import UserPreferenceStore
from bot.ai_help.orchestrator import AskResult, Orchestrator
from bot.ai_help.prometheus import PrometheusReader
from bot.ai_help.researcher import CodeResearcher, ResearchQueue
from bot.ai_help.sandbox import SourceSandbox
from bot.ai_help.sanitize import INVISIBLE, reply_budget, sanitize, split_for_chat, utf16_len, with_ai_prefix
from bot.ai_help.resumable import RESUMABLE_DIRNAME, ResumableSession, ResumableStore
from bot.ai_help.session_router import SessionRouter, fallback_decision, fresh_active_sessions
from bot.ai_help.session_store import SessionDigest, SessionHistoryStore
from bot.ai_help.sync import SourceRepoConfig, SourceSyncer, SyncResult
from bot.ai_help.transcript import (
    CURRENT_TRANSCRIPT,
    Transcript,
    cleanup_transcripts,
    drain_writes_async,
    new_session_id,
)
from bot.ai_help.types import (
    MODERATOR_ROLES,
    ActiveSessionSummary,
    AskContext,
    AskSession,
    Requester,
    ResearchTicket,
    RouteDecision,
    SessionRouteStatus,
    channel_changed,
)
from bot.ai_help.wiki import AsyncWikiFetcher, WikiRefresher, WikiRefreshResult, WikiStore
from bot.ai_help.writer import ChatWriter
from bot.config import KICK, Settings
from bot.identity import is_bot_user, is_ravenbot_user
from utils.utils import upload_to_bin

if TYPE_CHECKING:
    from bot.commands.event_manager import EventManager
    from bot.commands.global_context import GlobalContext

logger = logging.getLogger(__name__)

T = TypeVar("T")

SYNC_TICK_SECONDS = 60
CLEANUP_INTERVAL_SECONDS = 6 * 3600
# How often the live job state is checked for changes to push to the site.
LIVE_PUBLISH_INTERVAL_S = 1.0
# `!ask` session ids whose thread is remembered for the site.
SESSION_THREADS_KEPT = 2000
MAX_STEERS_PER_SESSION = 3
MAX_CONCURRENT_SESSIONS_PER_USER = 3
MAX_WAITING_SESSIONS_PER_USER = 3
STEER_LIMIT_REPLY = "Still finishing your earlier question — wait a moment before adding more."
SESSION_LIMIT_REPLY = "You already have several questions running — wait for one to finish first."
COOLDOWN_REPLY = "AI help is on a short break (usage limit). Try again in a few minutes."
ERROR_REPLY = "Sorry, I couldn't answer that right now."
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
    deferred_reply: str | None = None
    ai_written: bool = False

    def messages(self) -> tuple[str, ...]:
        """The 1-2 sanitized chat messages to post (empty if staying quiet).

        Text the model wrote starts with `[AI] `; canned replies don't.
        """
        parts = self.replies or ((self.reply,) if self.reply else ())
        if self.ai_written:
            return tuple(with_ai_prefix(p) for p in parts)
        return parts


# The model settings, checked for a provider prefix at startup: (variable, Settings field).
def stream_policies(s: Settings) -> dict[str, StreamPolicy]:
    """Each agent's request timers and minimum tokens per second, from the settings.

    An agent's `AI_HELP_<AGENT>_MIN_TPS` overrides `AI_HELP_MIN_TPS`; the researcher
    (and the audit, which uses its policy) has its own first-token and total timers.
    """
    base = StreamPolicy(
        first_token_s=s.ai_help_first_token_seconds,
        stall_s=s.ai_help_stream_stall_seconds,
        total_s=s.ai_help_request_total_seconds,
        min_tps=s.ai_help_min_tps,
        slow_grace_s=s.ai_help_slow_tps_grace_seconds,
        max_sunk_s=s.ai_help_slow_tps_max_sunk_seconds,
    )
    policies = {"default": base}
    for agent in ("orchestrator", "data", "router", "researcher", "invalidator", "writer"):
        override = getattr(s, f"ai_help_{agent}_min_tps")
        policy = base if override is None else replace(base, min_tps=override)
        if agent == "researcher":
            policy = replace(
                policy,
                first_token_s=s.ai_help_researcher_first_token_seconds,
                total_s=s.ai_help_researcher_request_total_seconds,
            )
        policies[agent] = policy
    return policies


MODEL_SETTINGS = (
    ("AI_HELP_ORCHESTRATOR_MODEL", "ai_help_orchestrator_model"),
    ("AI_HELP_DATA_MODEL", "ai_help_data_model"),
    ("AI_HELP_ROUTER_MODEL", "ai_help_router_model"),
    ("AI_HELP_RESEARCHER_MODEL", "ai_help_researcher_model"),
    ("AI_HELP_INVALIDATOR_MODEL", "ai_help_invalidator_model"),
    ("AI_HELP_WRITER_MODEL", "ai_help_writer_model"),
)
SESSION_REPLY_INDEX_SIZE = 300
"""How many of the bot's `!ask` chat lines are kept for matching Twitch replies."""
SESSION_REPLY_MAX_AGE_SECONDS = 6 * 3600
"""Replies to `!ask` lines older than this go through the session router."""
MIN_REPLY_PARENT_CHARS = 8
"""Shorter reply parents are too vague to match to one session."""


REPLY_QUOTE_CHARS = 200
"""How much of the replied-to line is quoted to the model."""


def quote_reply(parent_text: str, question: str) -> str:
    """`question` with the bot line it replies to quoted, so the model knows what it's about."""
    quoted = " ".join(parent_text.split())[:REPLY_QUOTE_CHARS]
    return f'(Replying to your message "{quoted}") {question}'


def normalize_chat_text(text: str) -> str:
    """`text` as Twitch shows it: lines joined with ` - ` and whitespace collapsed."""
    text = text.replace(INVISIBLE, "")
    return " ".join(" - ".join(text.splitlines()).split())


@dataclass
class SessionReply:
    """One chat line the bot sent for an `!ask` session, or the id of a caller's message that asked it."""

    caller_key: str
    text: str
    session: AskSession
    timestamp: float


@dataclass(frozen=True)
class ReplyTarget:
    """The `!ask` turn whose chat line a caller replied to on Twitch.

    Attributes:
        session: The turn that sent the line.
        latest: Whether that turn is the newest one of its thread that the bot
            still remembers sending lines for.
        quoted_question: The caller's text with the line they replied to quoted,
            for when the model can't tell which message the reply is about.
    """

    session: AskSession
    latest: bool
    quoted_question: str


def _reply_decision(
    target: ReplyTarget | None,
    open_sessions: list[AskSession],
    saved: list[ActiveSessionSummary],
) -> RouteDecision | None:
    """Steer or resume the thread a Twitch reply points at, or None to ask the router.

    A reply steers the turn it replied to while that turn runs, or else a newer turn
    of the same thread that is running, and resumes the thread once it is saved.
    """
    if target is None:
        return None
    replied = target.session
    for session in open_sessions:
        if session is replied:
            return RouteDecision(action="steer", target_session_id=session.session_id, reason="reply to its message")
    for session in open_sessions:
        if session.thread_id == replied.thread_id:
            return RouteDecision(
                action="steer", target_session_id=session.session_id, reason="reply to an earlier turn of its thread",
            )
    if any(s.session_id == replied.thread_id for s in saved):
        return RouteDecision(action="resume", target_session_id=replied.thread_id, reason="reply to its message")
    return None


class AiHelpService:
    """Everything behind `!ask`, `!aisync` and `!aistatus`.

    Args:
        settings: The bot settings.
        global_context: For the town manager, RavenNest and Twitch chat.
        channelbot_root: This repo's folder, for the allowlisted docs.
        client: Overrides the OpenCode client (tests).
        syncer: Overrides the source syncer (tests).
        event_manager: The bot's event manager, for live bot command helptext.
        help_store: Overrides the bot helptext store (tests).
        user_prefs: Overrides the per-user preference store (tests).
    """

    def __init__(
        self,
        settings: Settings,
        global_context: GlobalContext,
        *,
        channelbot_root: str | Path | None = None,
        client: OpenCodeClient | None = None,
        syncer: SourceSyncer | None = None,
        memory: MemoryStore | None = None,
        wiki_fetcher: AsyncWikiFetcher | None = None,
        event_manager: EventManager | None = None,
        help_store: BotHelpStore | None = None,
        user_prefs: UserPreferenceStore | None = None,
    ):
        self.settings = settings
        self.global_context = global_context
        self.loop: asyncio.AbstractEventLoop | None = None
        self.breaker = CircuitBreaker()
        self._tasks: list[asyncio.Task] = []
        self._sync_lock: asyncio.Lock | None = None
        # The game updater whose installs trigger a source sync (see `_attach_updater`)
        self._updater: Any = None
        self._sessions_lock = threading.Lock()
        # Keyed by caller only: a chatter's conversations follow them across channels.
        self._active_sessions: dict[str, list[tuple[AskSession, Transcript | None]]] = {}
        # Each recent `!ask` session's thread, so a research job outliving its turn still names it.
        self._session_threads: OrderedDict[str, str] = OrderedDict()
        # Each recent thread's latest caller context: where the conversation is now.
        self._thread_contexts: OrderedDict[str, AskContext] = OrderedDict()
        self._route_locks: dict[tuple[int, str], tuple[asyncio.Lock, int]] = {}
        self.last_sync_report: list[str] = []

        s = settings
        self.client = client or (
            OpenCodeClient.from_settings(
                s.opencode_api_key, s.ai_help_user_agent,
                go_base_url=s.opencode_go_base_url, zen_base_url=s.opencode_zen_base_url,
                policies=stream_policies(s), streaming=s.ai_help_streaming,
                degraded_s=s.ai_help_degraded_seconds,
            )
            if s.opencode_api_key else None
        )
        # A model without a usable provider prefix turns AI help off rather than failing mid-answer.
        self.model_errors: list[str] = []
        check_model = getattr(self.client, "check_model", None)
        if check_model is not None:
            for name, field in MODEL_SETTINGS:
                model = getattr(s, field)
                if model and (problem := check_model(model)) is not None:
                    self.model_errors.append(f"{name}: {problem}")
        if self.model_errors:
            logger.error("AI help is off, bad model settings: %s", "; ".join(self.model_errors))
            self.client = None
        if self.client is not None:
            breaker_for = getattr(self.client, "breaker_for", None)
            self.breaker = (
                breaker_for(s.ai_help_orchestrator_model)
                if breaker_for is not None and s.ai_help_orchestrator_model else self.client.breaker
            )
        self.transcripts_dir = s.ai_help_transcripts_dir or None
        # `!ask` documents go to the site (`/d/<doc_id>`) when it's on, else to BorkedBin.
        self.doc_store: DocumentStore | None = (
            DocumentStore(s.site_docs_path) if s.site_docs_active else None
        )
        doc_paste = self.site_paste if self.doc_store is not None else self.paste
        publish_document = self.publish_document if self.doc_store is not None else None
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
                             "release_date", s.ai_help_ravenbot_sync_interval_minutes,
                             follows="ravenfall_legacy"),
        ])
        self.user_limiter = SlidingWindowLimiter(s.ai_help_user_rate_limit, s.ai_help_user_rate_window_seconds)
        self.channel_limiter = SlidingWindowLimiter(s.ai_help_channel_rate_limit, s.ai_help_channel_rate_window_seconds)
        self.chat_log_buffer: ChatLogBuffer | None = None
        self.chat_log_store: ChatLogStore | None = None
        self.chat_mirror: ChatMirror | None = None
        self.chat_log: ChatLogReader | None = None
        if s.ai_help_chat_log_enabled:
            sources = tuple(part.strip() for part in s.ai_help_chat_log_sources.split(",") if part.strip())
            self.chat_log_buffer = ChatLogBuffer()
            self.chat_log_store = ChatLogStore()
            self.chat_mirror = ChatMirror(
                sources or DEFAULT_SOURCES,
                timeout=float(s.ai_help_chat_log_api_timeout_seconds),
                max_bytes=s.ai_help_chat_log_api_max_bytes,
                cache_seconds=float(s.ai_help_chat_log_cache_seconds),
            )
            self.chat_log = ChatLogReader(
                self.chat_log_store,
                self.chat_mirror,
                buffer=self.chat_log_buffer,
                retention_hours=s.ai_help_chat_log_retention_hours or DEFAULT_RETENTION_HOURS,
                max_days=s.ai_help_chat_log_max_days_per_query or DEFAULT_MAX_DAYS,
                max_lines=s.ai_help_chat_log_tool_max_lines or DEFAULT_MAX_LINES,
                max_chars=s.ai_help_chat_log_tool_max_chars or DEFAULT_MAX_CHARS,
                has_mirror=self._on_twitch,
            )
        self._bot_reply_lock = threading.Lock()
        self._bot_reply_dedupe: deque[tuple[str, str, float]] = deque(maxlen=100)
        self._session_replies: deque[SessionReply] = deque(maxlen=SESSION_REPLY_INDEX_SIZE)
        self._session_messages: deque[SessionReply] = deque(maxlen=SESSION_REPLY_INDEX_SIZE)
        # The channels `!ask` is on in, as `(login or "", room id)` pairs; set by the cog.
        self.ai_channels: Callable[[], list[tuple[str, str | None]]] | None = None
        self.memory = memory if memory is not None else MemoryStore()
        # Each chatter's own preferences, apart from the trusted stream memories.
        self.user_prefs = user_prefs if user_prefs is not None else UserPreferenceStore()
        # `!aisessions` and `!aimemories` pages on the site (`/h/<id>`, `/m/<id>`), when it's on.
        site_on = bool(s.site_public_url)
        self.history_pages: HistoryStore | None = (
            HistoryStore(Path(s.site_docs_path) / "history") if site_on else None
        )
        self.memory_pages: MemoryPages | None = (
            MemoryPages(Path(s.site_docs_path) / "memories") if site_on else None
        )
        self._memory_refresh_pending = False
        if self.memory_pages is not None:
            self.memory.on_change = self._memory_changed
        self.help_store = help_store or (
            BotHelpStore(event_manager, prefix=s.bot_command_prefix) if event_manager is not None else None
        )

        # Decided once here, so the data agent's prompt and tools never change while running.
        self.prometheus: PrometheusReader | None = None
        if s.ai_help_prometheus_enabled and s.prometheus_url:
            self.prometheus = PrometheusReader(
                s.prometheus_url,
                timeout_seconds=s.ai_help_prometheus_timeout_seconds,
                max_range_days=s.ai_help_prometheus_max_range_days,
                max_series=s.ai_help_prometheus_max_series,
                max_points=s.ai_help_prometheus_max_points,
                cache_seconds=s.ai_help_prometheus_cache_seconds,
                max_bytes=s.ai_help_prometheus_max_bytes,
                allowed_prefixes=tuple(
                    part.strip() for part in s.ai_help_prometheus_allowed_prefixes.split(",") if part.strip()
                ),
            )
        self.data_agent = (
            DataAgent(self.client, s.ai_help_data_model or s.ai_help_orchestrator_model, global_context,
                      item_values_path=s.item_values_path, kb=self.kb,
                      max_steps=s.ai_help_data_max_steps,
                      context_limit=s.ai_help_context_limit_tokens,
                      prometheus=self.prometheus,
                      site_docs=self.doc_store is not None)
            if self.client is not None else None
        )
        router_model = s.ai_help_router_model or s.ai_help_data_model or s.ai_help_orchestrator_model
        self.session_router: SessionRouter | None = (
            SessionRouter(self.client, router_model)
            if self.client is not None and router_model else None
        )
        self.researcher: CodeResearcher | None = None
        self.research_queue: ResearchQueue | None = None
        if self.client is not None and self.kb is not None and s.ai_help_researcher_model:
            self.researcher = CodeResearcher(
                self.client, s.ai_help_researcher_model, self.kb, self.sandbox,
                versions=self.syncer.stamps, paste=doc_paste, publish_document=publish_document,
                memory=self.memory, wiki=self.wiki, user_prefs=self.user_prefs,
                max_steps=s.ai_help_researcher_max_steps,
                steps_per_steer=s.ai_help_researcher_steps_per_steer,
                transcripts_dir=self.transcripts_dir,
                data_agent=self.data_agent,
                context_limit=s.ai_help_context_limit_tokens,
            )
            self.research_queue = ResearchQueue(
                self.researcher.run,
                user_cooldown_s=s.ai_help_deep_user_cooldown_seconds,
                hourly_limit=s.ai_help_deep_hourly_limit,
                daily_limit=s.ai_help_deep_daily_limit,
                max_queue_depth=s.ai_help_max_queue_depth,
                max_concurrency=s.ai_help_researcher_concurrency,
            )
        self.session_history = SessionHistoryStore(
            self.transcripts_dir,
            lookback_days=s.ai_help_session_history_days,
        )
        self.chat_transcripts = ChatTranscriptIndex(self.transcripts_dir)
        self.resumable = ResumableStore(
            Path(self.transcripts_dir) / RESUMABLE_DIRNAME if self.transcripts_dir else None,
            s.ai_help_followup_window_seconds,
        )
        self.writer: ChatWriter | None = (
            ChatWriter(self.client, s.ai_help_writer_model)
            if self.client is not None and s.ai_help_writer_model else None
        )
        self.orchestrator = (
            Orchestrator(
                self.client, s.ai_help_orchestrator_model, self.kb,
                data_agent=self.data_agent,
                research=self.submit_research if self.research_queue is not None else None,
                audit=self.submit_audit if self.research_queue is not None else None,
                research_queue=self.research_queue,
                cancel_task=self.cancel_research_task if self.research_queue is not None else None,
                list_pending_tasks=self.list_pending_research_tasks if self.research_queue is not None else None,
                make_send=self._sender,
                memory=self.memory,
                wiki=self.wiki,
                paste=doc_paste,
                publish_document=publish_document,
                update_nudge=s.ai_help_update_nudge_seconds,
                max_steps=s.ai_help_orchestrator_max_steps,
                steps_per_wake=s.ai_help_orchestrator_steps_per_wake,
                steps_per_steer=s.ai_help_orchestrator_steps_per_steer,
                max_total_steps=s.ai_help_orchestrator_max_total_steps,
                session_history=self.session_history,
                help_store=self.help_store,
                chat_log=self.chat_log,
                own_channels=self.own_channels,
                context_limit=s.ai_help_context_limit_tokens,
                writer=self.writer,
                user_prefs=self.user_prefs,
            )
            if self.client is not None and self.kb is not None and s.ai_help_orchestrator_model else None
        )
        self.invalidator = (
            Invalidator(self.kb, self.syncer, self.client, s.ai_help_invalidator_model,
                        max_steps=s.ai_help_invalidator_max_steps,
                        transcripts_dir=self.transcripts_dir,
                        context_limit=s.ai_help_context_limit_tokens)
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
        if not s.opencode_api_key:
            missing.append("OPENCODE_API_KEY")
        missing.extend(self.model_errors)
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
        try:
            loaded = await asyncio.to_thread(self.resumable.load)
            if loaded:
                logger.info("Loaded %d resumable !ask threads", loaded)
        except Exception:
            logger.error("Couldn't load saved !ask threads", exc_info=True)
        if self.research_queue is not None:
            self.research_queue.start()
        self._tasks.append(asyncio.create_task(self._background(), name="ai-help-background"))
        if self.settings.site_public_url:
            self._tasks.append(asyncio.create_task(self._publish_live_loop(), name="ai-help-site-push"))
        if self.chat_log_buffer is not None:
            self._tasks.append(asyncio.create_task(self._chat_log_writer(), name="ai-help-chat-log-writer"))
        self._attach_updater()

    def _attach_updater(self) -> None:
        """Hooks `_on_game_updated` into the game updater once there is one.

        The cog starts before `main.py` makes the `RFChannelManager`, so this is
        tried again on each background pass until the manager exists.
        """
        manager = getattr(self.global_context, "ravenfall_manager", None)
        updater = getattr(manager, "game_updater", None)
        if updater is None or updater is self._updater or not hasattr(updater, "add_on_updated"):
            return
        self._detach_updater()
        updater.add_on_updated(self._on_game_updated)
        self._updater = updater

    def _detach_updater(self) -> None:
        if self._updater is not None and hasattr(self._updater, "remove_on_updated"):
            self._updater.remove_on_updated(self._on_game_updated)
        self._updater = None

    async def stop(self) -> None:
        self._detach_updater()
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
        await self._flush_chat_log()
        __ = await drain_writes_async()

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
        last_doc_cleanup = 0.0
        last_history_cleanup = 0.0
        last_chat_prune = 0.0
        while True:
            try:
                self._attach_updater()
                if self.transcripts_dir and time.monotonic() - last_cleanup >= CLEANUP_INTERVAL_SECONDS:
                    last_cleanup = time.monotonic()
                    __ = await asyncio.to_thread(
                        cleanup_transcripts, self.transcripts_dir, self.settings.ai_help_transcript_retention_days,
                    )
                if self.doc_store is not None and time.monotonic() - last_doc_cleanup >= CLEANUP_INTERVAL_SECONDS:
                    last_doc_cleanup = time.monotonic()
                    try:
                        __ = await asyncio.to_thread(self.doc_store.cleanup)
                    except Exception:
                        logger.warning("Couldn't clean up the !ask documents folder", exc_info=True)
                if self.history_pages is not None and time.monotonic() - last_history_cleanup >= CLEANUP_INTERVAL_SECONDS:
                    last_history_cleanup = time.monotonic()
                    try:
                        __ = await asyncio.to_thread(self.history_pages.cleanup)
                    except Exception:
                        logger.warning("Couldn't remove old !aisessions pages", exc_info=True)
                if (
                    self.chat_log_store is not None
                    and self.chat_log is not None
                    and time.monotonic() - last_chat_prune >= PRUNE_INTERVAL_SECONDS
                ):
                    last_chat_prune = time.monotonic()
                    try:
                        __ = await self.chat_log_store.prune(self.chat_log.retention_hours)
                    except Exception:
                        logger.warning("Couldn't prune the AI help chat log", exc_info=True)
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
            # A cancel swallowed in the pass (an error raised while unwinding replaces it)
            # is only delivered once, so stop here rather than sleep through it.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError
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

    def doc_url(self, doc_id: str) -> str:
        """A published document's link for chat: `https://rf.borkedcube.moe/d/<doc_id>`."""
        return f"{self.settings.site_link_base}/d/{doc_id}"

    async def publish_document(self, pub: DocumentPublication) -> tuple[str, str | None] | None:
        """Publishes a draft on the site, updating its earlier publish in place.

        If the document can't be saved, its Markdown goes to BorkedBin instead
        (without its widgets), and the draft keeps its earlier site id.

        Args:
            pub: The draft's title, Markdown, widgets and earlier document id.

        Returns:
            `(link, document id)`, `(paste link, None)` after a fallback, or None.
        """
        store = self.doc_store
        if store is None:
            url = await self.paste(pub.title, pub.markdown, True) if pub.markdown.strip() else None
            return (url, None) if url else None
        try:
            saved = await asyncio.to_thread(
                store.save, pub.title, pub.markdown, [w.published() for w in pub.widgets], doc_id=pub.doc_id,
            )
        except Exception:
            logger.error("Couldn't save the !ask document; pasting it to BorkedBin instead", exc_info=True)
            if not pub.markdown.strip():
                return None
            url = await self.paste(pub.title, pub.markdown, True)
            return (url, None) if url else None
        return self.doc_url(saved.id), saved.id

    # The `!aisessions` and `!aimemories` pages

    def history_link(self, *, user_id: str | None, login: str | None, start: float, search: str = "") -> str | None:
        """Saves an `!aisessions` filter and returns its page's chat link (`https://rf.borkedcube.moe/h/<id>`), or None."""
        if self.history_pages is None:
            return None
        query = self.history_pages.save(user_id=user_id, login=login, start=start, search=search)
        return f"{self.settings.site_link_base}/h/{query.id}"

    async def memory_page_link(self, scope: str, channel_name: str) -> str | None:
        """Writes a scope's `!aimemories` page and returns its chat link (`https://rf.borkedcube.moe/m/<id>`), or None.

        Args:
            scope: A channel id (its memories and the global ones) or `GLOBAL_SCOPE`.
            channel_name: The channel's name, for the page's title.
        """
        pages = self.memory_pages
        if pages is None:
            return None
        page_id = await self._write_memory_page(pages, scope, channel_name)
        return f"{self.settings.site_link_base}/m/{page_id}"

    async def _write_memory_page(self, pages: MemoryPages, scope: str, channel_name: str) -> str:
        if scope == GLOBAL_SCOPE:
            entries = await self.memory.list_global()
        else:
            entries = await self.memory.list_for_channel(scope)
        return await asyncio.to_thread(pages.write, scope, channel_name, entries)

    def _memory_changed(self) -> None:
        """A memory changed: rewrites every memory page once, soon, on the main loop."""
        loop = self.loop
        if self.memory_pages is None or self._memory_refresh_pending or loop is None or loop.is_closed():
            return
        self._memory_refresh_pending = True

        def start() -> None:
            task = loop.create_task(self.refresh_memory_pages(), name="ai-help-memory-pages")
            self._tasks.append(task)
            task.add_done_callback(lambda t: self._tasks.remove(t) if t in self._tasks else None)

        try:
            loop.call_soon_threadsafe(start)
        except RuntimeError:
            self._memory_refresh_pending = False

    async def refresh_memory_pages(self) -> int:
        """Rewrites the page of every scope that has one. Returns how many were written."""
        self._memory_refresh_pending = False
        pages = self.memory_pages
        if pages is None:
            return 0
        written = 0
        for scope, name in (await asyncio.to_thread(pages.scopes)).items():
            try:
                __ = await self._write_memory_page(pages, scope, name)
                written += 1
            except Exception:
                logger.warning("Couldn't update the memory page of %s", name or "global", exc_info=True)
        return written

    async def site_paste(self, title: str, content: str, markdown: bool = True) -> str | None:
        """Publishes an overflowing answer as a new site document (BorkedBin if that fails).

        Args:
            title: The title.
            content: The Markdown.
            markdown: Unused; site documents are always Markdown.

        Returns:
            The link, or None.
        """
        _ = markdown
        store = self.doc_store
        if store is None:
            return await self.paste(title, content, True)
        try:
            saved = await asyncio.to_thread(store.save, title, content)
        except Exception:
            logger.error("Couldn't save the !ask answer document; pasting it to BorkedBin instead", exc_info=True)
            return await self.paste(title, content, True)
        return self.doc_url(saved.id)

    def _sender(
        self, ctx: AskContext, parent_session_id: str | None = None,
    ) -> Callable[[str], Awaitable[None]]:
        """Posts a late research answer where the conversation `parent_session_id` is now.

        A conversation steered or resumed from another channel since `ctx` asked
        answers in the newer channel, replying to the newer message.
        """
        async def send(text: str) -> None:
            target = self._current_context(ctx, parent_session_id)
            if target.platform == KICK:
                await self._send_on_kick(target, text)
                return
            chat = self.global_context.twitch_chat
            if chat is None:
                logger.warning("No Twitch chat to post the research answer in %s", target.channel_name)
                return
            # Every part replies to the asker's message, not only the first.
            await chat.send_message(target.channel_name, text, reply_id=target.message_id or None)
            self.record_bot_reply(target, text)

        return send

    async def _send_on_kick(self, target: AskContext, text: str) -> None:
        kick = self.global_context.kick
        if kick is None:
            logger.warning("No Kick chat to post the research answer in %s", target.channel_name)
            return
        result = await kick.send(str(target.channel_id), text, reply_to=target.message_id or None)
        if not result.ok:
            logger.warning("Kick didn't post a research answer in %s: %s", target.channel_name, result.error)

    def _on_twitch(self, channel_id: str) -> bool:
        """Whether a channel is one of Twitch's. A town that's only on Kick may have a Twitch channel's name."""
        manager = getattr(self.global_context, "ravenfall_manager", None)
        for channel in getattr(manager, "channels", None) or ():
            if str(getattr(channel, "channel_id", "")) == str(channel_id):
                return getattr(channel, "on_twitch", True) is not False
        return True

    def submit_research(
        self,
        topic: str,
        reason: str,
        existing_note_path: str | None,
        ctx: AskContext,
        question: str,
        parent_session_id: str,
        *,
        requester: Requester | None = None,
        town: str | None = None,
        target_user: str | None = None,
    ) -> ResearchTicket:
        """Queues deep research for the orchestrator's tool. Safe from any loop.

        Args:
            topic: What to research.
            reason: Why (for the transcript and the researcher's brief).
            existing_note_path: A stale note to update, if any.
            ctx: Trusted facts about the caller.
            question: The caller's (combined) question.
            parent_session_id: The `!ask` session that asked.
            requester: Pre-built requester (with a fallback send), or None to build one.
            town: A town the question's live context is about, if known.
            target_user: A player the question is about, when not the caller.

        Returns:
            The admission ticket.
        """
        if self.research_queue is None:
            return ResearchTicket("disabled")
        req = requester or Requester(ctx, question, self._sender(ctx, parent_session_id), parent_session_id)
        return self.research_queue.submit(
            topic, reason, existing_note_path, req, town=town, target_user=target_user,
        )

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
        requester: Requester | None = None,
        town: str | None = None,
        target_user: str | None = None,
    ) -> ResearchTicket:
        """Queues a knowledge audit job against the source code. Safe from any loop.

        Args:
            topic: What to audit.
            suspected_issue: What the caller thinks is wrong, if anything.
            existing_note_path: The note to audit, if known.
            ctx: Trusted facts about the caller.
            question: The caller's (combined) question.
            parent_session_id: The `!ask` session that asked.
            bypass_user_cooldown: `!aiaudit` skips the per-user cooldown.
            requester: Pre-built requester (with a fallback send), or None to build one.
            town: A town the question's live context is about, if known.
            target_user: A player the question is about, when not the caller.

        Returns:
            The admission ticket.
        """
        if self.research_queue is None:
            return ResearchTicket("disabled")
        req = requester or Requester(ctx, question, self._sender(ctx, parent_session_id), parent_session_id)
        return self.research_queue.submit(
            topic,
            "knowledge audit",
            existing_note_path,
            req,
            mode="audit",
            suspected_issue=suspected_issue,
            bypass_user_cooldown=bypass_user_cooldown,
            town=town,
            target_user=target_user,
        )

    def list_pending_research_tasks(self, ctx: AskContext) -> list[dict[str, Any]]:
        """List queued or running research/audit jobs visible to `ctx`. Safe from any loop."""
        if self.research_queue is None:
            return []
        is_mod = ctx.caller_role in MODERATOR_ROLES
        return self.research_queue.pending_jobs(
            caller_user_id=ctx.caller_user_id,
            caller_username=ctx.caller_username,
            include_all=is_mod,
        )

    def cancel_research_task(
        self,
        job_id: str | None,
        ctx: AskContext,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Cancel a queued or running research/audit job for `ctx`. Safe from any loop."""
        if self.research_queue is None:
            return {"status": "disabled", "cancelled": False, "message": "Deep research is disabled."}
        is_mod = ctx.caller_role in MODERATOR_ROLES
        return self.research_queue.cancel(
            job_id,
            caller_user_id=ctx.caller_user_id,
            caller_username=ctx.caller_username,
            allow_any=is_mod,
            reason=reason,
        )

    # Chat history

    def _author_kind(self, author_id: str | None) -> str:
        """Classifies a chat author as user, ravenbot or self."""
        if not author_id:
            return "user"
        value = str(author_id)
        settings = self.settings
        if settings.ravenbot_user_id and value == str(settings.ravenbot_user_id) or is_ravenbot_user(value):
            return "ravenbot"
        if settings.bot_user_id and value == str(settings.bot_user_id) or is_bot_user(value):
            return "self"
        return "user"

    def _remember_bot_reply(self, channel_id: str, text: str, timestamp: float) -> None:
        cleaned = " ".join(text.replace(INVISIBLE, "").split())
        with self._bot_reply_lock:
            self._bot_reply_dedupe.append((str(channel_id), cleaned, timestamp))

    def remember_session_reply(self, ctx: AskContext, session: AskSession, text: str) -> None:
        """Remembers a chat line the bot sent for `session`, so a Twitch reply to it can find the session."""
        cleaned = normalize_chat_text(text)
        if not cleaned:
            return
        key = self._session_key(ctx)
        with self._bot_reply_lock:
            self._session_replies.append(SessionReply(key, cleaned, session, time.time()))

    def remember_session_message(self, ctx: AskContext, session: AskSession, message_id: str | None) -> None:
        """Remembers that the caller's chat message `message_id` asked or steered `session`.

        Some chat clients (Chatterino's reply threads) reply to the first message
        of a thread, the caller's own `!ask`, rather than to the bot's answer.
        """
        if not message_id:
            return
        key = self._session_key(ctx)
        with self._bot_reply_lock:
            self._session_messages.append(SessionReply(key, str(message_id), session, time.time()))

    def find_session_by_message(self, ctx: AskContext, message_id: str, question: str) -> ReplyTarget | None:
        """The turn that the caller's own chat message `message_id` asked or steered, or None.

        A reply to the message that started a conversation is about the whole
        conversation, so it continues the thread's current turn without a quote.
        """
        caller_key = self._session_key(ctx)
        cutoff = time.time() - SESSION_REPLY_MAX_AGE_SECONDS
        with self._bot_reply_lock:
            for entry in reversed(self._session_messages):
                if entry.timestamp < cutoff:
                    break
                if entry.caller_key == caller_key and entry.text == message_id:
                    return ReplyTarget(entry.session, True, question)
        return None

    def find_replied_session(self, ctx: AskContext, parent_text: str, question: str) -> ReplyTarget | None:
        """The caller's own `!ask` turn that sent `parent_text`, newest first, or None.

        Twitch gives the parent of a reply as text only (and the vendored IRC parser
        cuts it at the first `=`), so the parent counts as sent by a turn when it is
        part of one of that turn's chat lines.

        Args:
            ctx: Who replied and where.
            parent_text: The bot's line they replied to.
            question: Their reply, used for `ReplyTarget.quoted_question`.
        """
        parent = normalize_chat_text(parent_text)
        if len(parent) < MIN_REPLY_PARENT_CHARS:
            return None
        caller_key = self._session_key(ctx)
        cutoff = time.time() - SESSION_REPLY_MAX_AGE_SECONDS
        with self._bot_reply_lock:
            entries = [e for e in self._session_replies if e.timestamp >= cutoff and e.caller_key == caller_key]
        for index in range(len(entries) - 1, -1, -1):
            if parent not in entries[index].text:
                continue
            replied = entries[index].session
            latest = not any(
                e.session is not replied and e.session.thread_id == replied.thread_id
                for e in entries[index + 1:]
            )
            return ReplyTarget(replied, latest, quote_reply(parent_text, question))
        return None

    def _is_bot_reply_echo(self, channel_id: str, text: str, timestamp: float) -> bool:
        """Whether this self-authored line is the IRC echo of a reply we already recorded."""
        cleaned = " ".join(text.replace(INVISIBLE, "").split())
        cutoff = timestamp - 15.0
        with self._bot_reply_lock:
            while self._bot_reply_dedupe and self._bot_reply_dedupe[0][2] < cutoff:
                self._bot_reply_dedupe.popleft()
            for index, (chan, value, _) in enumerate(self._bot_reply_dedupe):
                if chan == str(channel_id) and value == cleaned:
                    del self._bot_reply_dedupe[index]
                    return True
        return False

    def record_chat_message(
        self,
        channel_id: str,
        channel_name: str,
        author: str,
        author_id: str | None,
        text: str,
        message_id: str | None = None,
        *,
        author_name: str | None = None,
        reply_to_message_id: str | None = None,
        timestamp: float | None = None,
    ) -> bool:
        """Remembers one incoming chat line for the local chat log.

        Every message is kept: commands, game output, RavenBot and the bot's own
        lines included.
        """
        if self.chat_log_buffer is None:
            return False
        now = normalize_timestamp(timestamp, default=time.time())
        kind = self._author_kind(author_id)
        if kind == "self" and self._is_bot_reply_echo(channel_id, text, now):
            return False
        self.chat_log_buffer.append(ChatLogEntry(
            channel_id=str(channel_id),
            channel_name=channel_name,
            author=author,
            text=text,
            timestamp=now,
            author_id=author_id,
            author_name=author_name or author,
            kind=kind,
            message_id=message_id,
            reply_to_message_id=reply_to_message_id,
        ))
        return True

    def record_bot_reply(self, ctx: AskContext, text: str) -> None:
        """Remembers one of the helper's own replies to `ctx.caller_username`.

        Not on Kick, where everything the bot posts comes back as a chat message.
        """
        if self.chat_log_buffer is None or ctx.platform == KICK:
            return
        now = time.time()
        self.chat_log_buffer.append(ChatLogEntry(
            channel_id=str(ctx.channel_id),
            channel_name=ctx.channel_name,
            author="bot",
            text=text,
            timestamp=now,
            author_name="bot",
            kind="self",
        ))
        self._remember_bot_reply(ctx.channel_id, text, now)

    async def _flush_chat_log(self) -> None:
        """Writes staged chat lines to SQLite, putting them back if the write fails."""
        store = self.chat_log_store
        buffer = self.chat_log_buffer
        if store is None or buffer is None:
            return
        batch = buffer.drain(1000)
        if not batch:
            return
        try:
            await store.add_many(batch)
        except Exception:
            logger.warning("Couldn't write chat log lines to the database", exc_info=True)
            buffer.requeue(batch)

    async def _chat_log_writer(self) -> None:
        while True:
            await asyncio.sleep(WRITER_TICK_SECONDS)
            try:
                await self._flush_chat_log()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Chat log writer pass failed", exc_info=True)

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

    @staticmethod
    def _session_key(ctx: AskContext) -> str:
        """The caller's key. Conversations belong to the chatter, not the channel."""
        return str(ctx.caller_user_id or ctx.caller_username.lower())

    def _acquire_route_lock(self, key: str) -> tuple[tuple[int, str], asyncio.Lock]:
        """Get or create a loop-local async lock for serializing session routing per caller."""
        lock_key = (id(asyncio.get_running_loop()), key)
        with self._sessions_lock:
            lock, refs = self._route_locks.get(lock_key, (None, 0))
            if lock is None:
                lock = asyncio.Lock()
            self._route_locks[lock_key] = (lock, refs + 1)
            return lock_key, lock

    def _release_route_lock(self, lock_key: tuple[int, str]) -> None:
        """Decrement refcount and drop an unused routing lock."""
        with self._sessions_lock:
            entry = self._route_locks.get(lock_key)
            if entry is None:
                return
            lock, refs = entry
            if refs <= 1:
                __ = self._route_locks.pop(lock_key, None)
            else:
                self._route_locks[lock_key] = (lock, refs - 1)

    def try_open_if_idle(
        self,
        ctx: AskContext,
        question: str,
        *,
        reply_fn: Callable[[str], Awaitable[None]] | None = None,
    ) -> AskSession | None:
        """Atomically open a new `!ask` session if this caller has no active sessions.

        Args:
            ctx: Trusted facts about who asked and where.
            question: The chatter's question text.
            reply_fn: Reply coroutine targeting the caller's message.

        Returns:
            The new `AskSession` if the caller was idle, or `None` if at least one
            active session or saved thread (within the follow-up window) exists and
            the session router should decide.
        """
        key = self._session_key(ctx)
        if self.resumable.has_any(key):
            return None
        with self._sessions_lock:
            entries = self._active_sessions.get(key)
            if entries:
                open_entries = [entry for entry in entries if entry[0].snapshot_summary() is not None]
                if open_entries:
                    self._active_sessions[key] = open_entries
                    return None
                __ = self._active_sessions.pop(key, None)
            session = AskSession(
                ctx,
                initial_question=question,
                reply_fn=reply_fn,
                max_steers=MAX_STEERS_PER_SESSION,
            )
            self._active_sessions[key] = [(session, None)]
            return session

    async def route_or_begin(
        self,
        ctx: AskContext,
        question: str,
        *,
        reply_fn: Callable[[str], Awaitable[None]] | None = None,
        reply_target: ReplyTarget | None = None,
    ) -> tuple[SessionRouteStatus, AskSession | None, RouteDecision | None]:
        """Route an incoming `!ask` using the session router, or open a new session.

        When the caller has no open sessions and no saved threads, opens a new
        session immediately without calling the router model. Otherwise asks
        `self.session_router` whether to steer a specific active session, resume a
        saved thread (a new session that continues it), or launch an independent
        concurrent session.

        Args:
            ctx: Trusted facts about who asked and where.
            question: The chatter's question or follow-up text.
            reply_fn: Reply coroutine targeting the caller's newest message.
            reply_target: The turn whose chat line the caller replied to on
                Twitch. Its thread is steered while one of its turns runs, and
                resumed once it is saved, without asking the router. The question
                quotes the replied-to line unless it came from the thread's newest
                turn and the thread is continued directly.

        Returns:
            `(status, session, decision)` where status is `"new"`, `"resumed"`,
            `"steered"`, `"limit_reached"`, or `"session_limit_reached"`. A
            `"resumed"` session has `resume_thread_id` set. A new or resumed
            session's `initial_question` is the question it should answer.
        """
        key = self._session_key(ctx)
        lock_key, route_lock = self._acquire_route_lock(key)
        try:
            async with route_lock:
                saved_threads = self.resumable.threads_for(key)
                with self._sessions_lock:
                    entries = self._active_sessions.get(key, [])
                    snapshots: list[ActiveSessionSummary] = []
                    open_entries: list[tuple[AskSession, Transcript | None]] = []
                    for active_session, active_transcript in entries:
                        summary = active_session.snapshot_summary()
                        if summary is not None:
                            open_entries.append((active_session, active_transcript))
                            snapshots.append(summary)
                    # A thread that is being resumed right now can't be resumed again.
                    busy_threads = {s.resume_thread_id for s, _t in open_entries if s.resume_thread_id}
                    now = time.time()
                    saved = [t.summary(now) for t in saved_threads if t.thread_id not in busy_threads]
                    if open_entries:
                        self._active_sessions[key] = open_entries
                    elif not saved:
                        __ = self._active_sessions.pop(key, None)
                        if reply_target is not None:
                            question = reply_target.quoted_question
                        session = AskSession(
                            ctx,
                            initial_question=question,
                            reply_fn=reply_fn,
                            max_steers=MAX_STEERS_PER_SESSION,
                        )
                        self._active_sessions[key] = [(session, None)]
                        return "new", session, None

                decision = _reply_decision(reply_target, [s for s, _t in open_entries], saved)
                if reply_target is not None and not (decision is not None and reply_target.latest):
                    question = reply_target.quoted_question
                used_router = decision is None and self.session_router is not None
                if decision is not None:
                    pass
                elif self.session_router is not None:
                    decision = await self.session_router.decide(
                        snapshots,
                        question,
                        saved_sessions=saved,
                        channel_name=ctx.channel_name,
                        caller_username=ctx.caller_username,
                    )
                else:
                    # Like the router, never fall back onto a stale (likely hung) session.
                    decision = fallback_decision(fresh_active_sessions(snapshots), saved, "session router unavailable")

                router_model = self.session_router.model if used_router else None
                moved_note: str | None = None
                if decision.action == "steer":
                    target = next(
                        (s for s, _t in open_entries if s.session_id == decision.target_session_id), None,
                    )
                    if target is not None:
                        moved_note = await self._moved_note(target.latest_context(), ctx)
                with self._sessions_lock:
                    entries = self._active_sessions.get(key, [])
                    if decision.action == "steer":
                        for active_session, active_transcript in entries:
                            if active_session.session_id != decision.target_session_id:
                                continue
                            steer_status = active_session.steer(
                                question,
                                message_id=ctx.message_id,
                                reply_fn=reply_fn,
                                ctx=ctx,
                                note=moved_note,
                            )
                            if steer_status == "steered":
                                self._remember_thread_context_locked(active_session.thread_id, ctx)
                                if active_transcript is not None:
                                    active_transcript.event(
                                        "session_router",
                                        action="steer",
                                        target_session_id=active_session.session_id,
                                        reason=decision.reason,
                                        fallback=decision.fallback,
                                        model=router_model,
                                        **decision.usage_fields(),
                                        text=question,
                                        message_id=ctx.message_id,
                                    )
                                    active_transcript.event(
                                        "steer", text=question, message_id=ctx.message_id,
                                        channel=ctx.channel_name,
                                    )
                                return "steered", active_session, decision
                            if steer_status == "limit_reached":
                                if active_transcript is not None:
                                    active_transcript.event(
                                        "session_router",
                                        action="steer",
                                        target_session_id=active_session.session_id,
                                        reason=decision.reason,
                                        fallback=decision.fallback,
                                        model=router_model,
                                        **decision.usage_fields(),
                                        result="limit_reached",
                                        text=question,
                                        message_id=ctx.message_id,
                                    )
                                return "limit_reached", active_session, decision
                            break

                    resume_thread: ResumableSession | None = None
                    if decision.action == "resume" and decision.target_session_id:
                        busy = {s.resume_thread_id for s, _t in entries if s.resume_thread_id}
                        if decision.target_session_id not in busy:
                            resume_thread = next(
                                (t for t in saved_threads if t.thread_id == decision.target_session_id), None,
                            )

                    # The router chose `new_session` or `resume`, or the chosen steer target
                    # closed while routing. Open a fresh concurrent session up to the per-user caps:
                    # parked (waiting_for_children) sessions don't consume the working budget,
                    # but both groups are capped separately so background research can't pile up.
                    open_entries = [entry for entry in entries if entry[0].snapshot_summary() is not None]
                    working = [entry for entry in open_entries if entry[0].state == "working"]
                    if (
                        len(working) >= MAX_CONCURRENT_SESSIONS_PER_USER
                        or len(open_entries) >= MAX_CONCURRENT_SESSIONS_PER_USER + MAX_WAITING_SESSIONS_PER_USER
                    ):
                        self._active_sessions[key] = open_entries
                        return "session_limit_reached", None, decision
                    session = AskSession(
                        ctx,
                        initial_question=question,
                        reply_fn=reply_fn,
                        max_steers=MAX_STEERS_PER_SESSION,
                    )
                    open_entries.append((session, None))
                    self._active_sessions[key] = open_entries
                    if resume_thread is not None:
                        session.resume_thread_id = resume_thread.thread_id
                        session.thread_id = resume_thread.thread_id
                        session.turn = resume_thread.turn + 1
                        return "resumed", session, decision
                    return "new", session, decision
        finally:
            self._release_route_lock(lock_key)

    async def own_channels(self) -> dict[str, str | None]:
        """The bot's own channels as `{login: room id}`: its towns (`channels.json`) and the channels `!ask` is on in.

        `chat_log` can read only these. A channel `!ask` is on in by id alone is
        named from the newest local chat line of that room.
        """
        out: dict[str, str | None] = {}
        manager = getattr(self.global_context, "ravenfall_manager", None)
        for channel in getattr(manager, "channels", None) or ():
            name = str(getattr(channel, "channel_name", "") or "").strip().lstrip("#").lower()
            if name:
                out[name] = str(getattr(channel, "channel_id", "") or "") or None
        provider = self.ai_channels
        if provider is not None:
            known_ids = {v for v in out.values() if v}
            for name, room_id in provider():
                login = str(name or "").strip().lstrip("#").lower()
                if not login and room_id and room_id not in known_ids and self.chat_log_store is not None:
                    login = await self.chat_log_store.room_name_for(str(room_id)) or ""
                if login:
                    out.setdefault(login, str(room_id) if room_id else None)
        return out

    async def _moved_note(self, before: AskContext, after: AskContext) -> str | None:
        """The trusted note for a conversation moving from `before`'s channel to `after`'s, or None."""
        if self.orchestrator is None or not channel_changed(before, after):
            return None
        return await self.orchestrator.moved_note(before.channel_name, after)

    def release_session(self, ctx: AskContext, session: AskSession | None) -> None:
        """Close and unregister an active `!ask` session. Safe to call more than once."""
        if session is None:
            return
        key = self._session_key(ctx)
        with self._sessions_lock:
            session.close()
            entries = self._active_sessions.get(key)
            if entries is not None:
                remaining = [entry for entry in entries if entry[0] is not session]
                if remaining:
                    self._active_sessions[key] = remaining
                else:
                    __ = self._active_sessions.pop(key, None)

    async def ask(
        self,
        ctx: AskContext,
        question: str,
        *,
        on_update: Callable[[str], Awaitable[None]] | None = None,
        on_deferred: Callable[[str], Awaitable[None]] | None = None,
        session: AskSession | None = None,
        route_decision: RouteDecision | None = None,
    ) -> AskOutcome:
        """Answers one `!ask`. Rate limits and bans are checked by the caller first.

        Args:
            ctx: Trusted facts about who asked and where.
            question: The chatter's question.
            on_update: Posts a sanitized mid-work chat update when there is no
                session reply channel (the session's latest reply wins).
            on_deferred: Optional callback invoked with a sanitized "still working" notice
                if the orchestrator is still working after `ai_help_frontend_timeout_seconds`
                with nothing posted to chat (each mid-work update restarts the wait)
                and isn't parked on a background check. The ask itself has no time limit.
            session: Optional `AskSession` registered via `try_open_if_idle()` or `route_or_begin()`.
            route_decision: Optional `RouteDecision` recorded on the new session's transcript.

        Returns:
            The sanitized reply (or None to stay quiet) and what happened.
        """
        if self.orchestrator is None:
            self.release_session(ctx, session)
            return AskOutcome(None, "not_configured")
        budget = reply_budget(ctx.caller_username)
        if self.breaker.retry_after() > 0:
            self.release_session(ctx, session)
            return AskOutcome(sanitize(COOLDOWN_REPLY, budget), "circuit_open")
        resume: ResumableSession | None = None
        if session is not None and session.resume_thread_id:
            resume = self.resumable.get_copy(session.resume_thread_id)
            if resume is None:
                logger.info("!ask thread %s expired before it could be resumed", session.resume_thread_id)
        session_id = new_session_id()
        thread_id = resume.thread_id if resume is not None else session_id
        turn = resume.turn + 1 if resume is not None else 1
        if session is not None:
            session.thread_id = thread_id
            session.turn = turn
        self._remember_thread(session_id, thread_id)
        self._remember_thread_context(thread_id, ctx)
        transcript = Transcript(
            self.transcripts_dir, "ask", session_id,
            channel=ctx.channel_name, caller=ctx.caller_username, caller_role=ctx.caller_role,
            channel_id=ctx.channel_id, caller_user_id=ctx.caller_user_id,
            question=question, thread_id=thread_id, turn=turn,
            models={
                "orchestrator": self.settings.ai_help_orchestrator_model,
                "data": self.settings.ai_help_data_model or self.settings.ai_help_orchestrator_model,
                "router": self.session_router.model if self.session_router is not None else None,
                "writer": self.writer.model if self.writer is not None else None,
            },
        )
        session_token = CURRENT_TRANSCRIPT.set(transcript)
        if session is not None:
            session.attach_transcript(transcript)
        if route_decision is not None:
            transcript.event(
                "session_router",
                action=route_decision.action,
                target_session_id=route_decision.target_session_id,
                reason=route_decision.reason,
                fallback=route_decision.fallback,
                model=self.session_router.model if self.session_router is not None else None,
                **route_decision.usage_fields(),
            )
        if session is not None:
            key = self._session_key(ctx)
            with self._sessions_lock:
                entries = self._active_sessions.get(key)
                if entries is not None:
                    for idx, (active_session, _existing_transcript) in enumerate(entries):
                        if active_session is session:
                            entries[idx] = (session, transcript)
                            break

        reply: str | None = None
        outcome = AskOutcome(None, "answered", session_id=transcript.session_id)

        recent_sessions: list[dict[str, Any]] | None = None
        if self.session_history is not None:
            recent_sessions = await self.session_history.recent_sessions(ctx.caller_user_id)
            if not recent_sessions:
                recent_sessions = None

        # No time limit on the ask: only tools time out. The "still working" notice
        # goes out once after `ai_help_frontend_timeout_seconds` of silence (a mid-work
        # update restarts the wait), unless parked on a background check (that park
        # already told the chatter they'll be pinged).
        notice_after = float(self.settings.ai_help_frontend_timeout_seconds)
        can_defer = on_deferred is not None and notice_after > 0
        ask_done = False
        sending_defer = False
        parked = False
        defer_task: asyncio.Task[None] | None = None
        last_posted = time.monotonic()

        def _on_posted() -> None:
            """A mid-work update reached chat: the notice waits a full timeout again."""
            nonlocal last_posted
            last_posted = time.monotonic()

        def _on_park(children: list[str]) -> None:
            """Suppress the "still working" notice while parked on background code checks."""
            nonlocal parked
            parked = True
            logger.debug("!ask parked on background checks: %s", ", ".join(children))

        async def _send_deferred() -> None:
            nonlocal sending_defer
            try:
                while True:
                    wait = last_posted + notice_after - time.monotonic()
                    if wait <= 0:
                        break
                    await asyncio.sleep(wait)
                if ask_done or parked:
                    return
                hint = self._sessions_hint_due(session)
                hint_text = sessions_hint(thread_id) if hint else ""
                notice = sanitize(DEFERRED_REPLY, budget - utf16_len(hint_text))
                if not notice or ask_done or parked:
                    return
                sending_defer = True
                outcome.deferred_reply = notice
                transcript.event("deferred", after_s=notice_after, text=notice)
                await transcript.flush()
                reply_fn = (session.latest_reply() if session is not None else None) or on_deferred
                assert reply_fn is not None
                if hint and session is not None:
                    session.research_hint_sent = True
                    notice += hint_text
                await reply_fn(notice)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Deferred reply notice failed: %r", exc)
                transcript.event("deferred_reply_error", error=repr(exc))

        if can_defer:
            defer_task = asyncio.create_task(_send_deferred(), name="ai-help-deferred")

        result: AskResult | None = None
        saved_thread: str | None = None
        try:
            result = await self.orchestrator.ask(
                ctx,
                question,
                transcript,
                on_update=on_update,
                update_nudge=self.settings.ai_help_update_nudge_seconds,
                session=session,
                on_park=_on_park,
                on_posted=_on_posted,
                recent_sessions=recent_sessions,
                thread_id=thread_id,
                resume=resume,
            )
            outcome.research = result.research
            outcome.paste_url = result.paste_url
            text = result.reply.strip()
            outcome.ai_written = bool(text)
            if not text and result.research is not None and result.research.status in ("queued", "already_in_progress"):
                text = RESEARCH_DEFAULT_REPLY
            if result.paste_url and result.paste_url not in text:
                text = f"{text} {result.paste_url}".strip()
            # A code check still running after the reply answers later: say where to follow it.
            hint = self._final_hint_due(session, result.research)
            hint_text = sessions_hint(thread_id) if hint else ""
            room = utf16_len(hint_text)
            full_reply = text or ERROR_REPLY
            # Every part is a Twitch reply to the caller, and the command framework
            # re-splits a reply longer than `reply_budget` (cutting it mid-sentence),
            # so the second part gets the same budget as the first.
            parts = split_for_chat(
                full_reply, budget - room, continuation_budget=budget - room, max_parts=2,
            )
            if parts is None:
                truncated = sanitize(full_reply, budget - room)
                if truncated:
                    transcript.record_truncated(
                        full_text=full_reply, sent_text=truncated, source="final", budget=budget - room,
                    )
                parts = [truncated]
            parts = [p for p in parts if p]
            if hint and parts:
                parts[-1] += hint_text
                if session is not None:
                    session.research_hint_sent = True
            outcome.replies = tuple(parts)
            reply = " ".join(outcome.replies) if outcome.replies else None
            # Saved before the session is released, so the chatter's next !ask sees it.
            saved_thread = self._save_thread(ctx, question, session, result, resume, reply, transcript)
        except (AiUnavailableError, QuotaExceededError) as e:
            transcript.error(repr(e))
            outcome.reason = "quota"
            reply = sanitize(COOLDOWN_REPLY, budget)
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
            self.release_session(ctx, session)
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
            if saved_thread is not None:
                try:
                    __ = await asyncio.to_thread(self.resumable.persist, saved_thread)
                except Exception:
                    logger.warning("Couldn't save !ask thread %s", saved_thread, exc_info=True)
            digest = self._build_session_digest(
                ctx, question, session, result if result is not None else AskResult(reply=""),
                outcome, reply, transcript,
            )
            transcript.event("session_digest", **digest.to_event())
            await transcript.close(reply, outcome=outcome.reason)
            CURRENT_TRANSCRIPT.reset(session_token)
            if self.session_history is not None:
                self.session_history.record(digest)
        if not outcome.replies and reply:
            outcome.replies = (reply,)
        outcome.reply = reply
        if reply and outcome.reason == "answered":
            # A follow-up from another channel moved the answer there.
            self.record_bot_reply(session.latest_context() if session is not None else ctx, reply)
        return outcome

    def _save_thread(
        self,
        ctx: AskContext,
        question: str,
        session: AskSession | None,
        result: AskResult,
        resume: ResumableSession | None,
        reply: str | None,
        transcript: Transcript,
    ) -> str | None:
        """Keep an answered turn's conversation so the chatter can follow up.

        Only an answered turn is saved: an error, quota refusal, or cancellation
        never gets here, so the earlier saved turn of a resumed thread stays as it
        was. Saved in memory only; the caller persists it.

        Returns:
            The saved thread id, or None if nothing was saved.
        """
        if not self.resumable.enabled or result.state is None or not result.thread_id:
            return None
        steers = session.steered_texts() if session is not None else []
        continued = resume if resume is not None and result.resumed else None
        # The channel the conversation was last active in (a steer may have moved it).
        if session is not None:
            ctx = session.latest_context()
        thread = ResumableSession(
            thread_id=result.thread_id,
            channel_key=str(ctx.channel_id or ctx.channel_name),
            caller_key=self._session_key(ctx),
            channel_name=ctx.channel_name,
            caller_username=ctx.caller_username,
            turn=result.turn,
            finished_at=time.time(),
            questions=[*(continued.questions if continued is not None else []), question, *steers],
            last_reply=reply or result.reply,
            messages=result.state["messages"],
            document=result.state.get("document"),
            subagents=list(result.state.get("subagents") or []),
            context=dict(result.state.get("context") or {}),
            metadata=dict(result.state.get("metadata") or {}),
            last_session_id=transcript.session_id,
            user_prefs_digest=str(result.state.get("user_prefs_digest") or ""),
        )
        self.resumable.put(thread)
        transcript.event(
            "thread_saved", thread_id=thread.thread_id, turn=thread.turn, messages=len(thread.messages),
            subagents=len(thread.subagents), prompt_tokens=thread.prompt_tokens,
            compaction_count=thread.compaction_count,
        )
        return thread.thread_id

    def _build_session_digest(
        self,
        ctx: AskContext,
        question: str,
        session: AskSession | None,
        result: Any,
        outcome: AskOutcome,
        reply: str | None,
        transcript: Transcript,
    ) -> SessionDigest:
        """Summarize one finished `!ask` session for the history store and transcript.

        Args:
            ctx: Trusted facts about the caller.
            question: The chatter's original question.
            session: The live steering session, when there was one.
            result: The orchestrator's `AskResult`.
            outcome: The service-level outcome (reason, deferred notice).
            reply: The sanitized final reply, if any.
            transcript: The session transcript.

        Returns:
            The recorded `SessionDigest`.
        """
        interim = list(result.interim_replies)
        if outcome.deferred_reply is not None:
            interim.append(outcome.deferred_reply)
        subagents = list(result.subagents)
        notes_written = sorted({
            str(note)
            for entry in subagents
            for note in (entry.get("notes_written") or [])
        })
        # Data children's tool calls reach this transcript; researcher/audit jobs
        # keep their own transcript, so their entries carry `private_data`.
        has_private = transcript.used_tool("get_town_bot_state") or any(
            entry.get("private_data") for entry in subagents
        )
        thread_id = getattr(result, "thread_id", None) or transcript.header.get("thread_id")
        turn = getattr(result, "turn", None) if getattr(result, "thread_id", None) else transcript.header.get("turn")
        return SessionDigest(
            session_id=transcript.session_id,
            trigger="ask",
            thread_id=thread_id,
            turn=int(turn) if isinstance(turn, int) else None,
            started_at=transcript.started.isoformat(),
            finished_at=datetime.now(UTC).isoformat(),
            channel_name=ctx.channel_name,
            channel_id=ctx.channel_id,
            caller_username=ctx.caller_username,
            caller_user_id=ctx.caller_user_id,
            question=question,
            steers=session.steered_texts() if session is not None else [],
            notes_read=list(result.notes_read),
            notes_written=notes_written,
            wiki_read=list(result.wiki_read),
            subagents=subagents,
            document_title=result.document_title,
            document_content=result.document_content,
            document_widgets=list(result.document_widgets),
            paste_url=result.paste_url,
            interim_replies=interim,
            final_reply=reply,
            outcome_reason=outcome.reason,
            has_private_caller_data=has_private,
        )

    # !aistatus

    # `!aisessions`

    @staticmethod
    def _sessions_hint_due(session: AskSession | None) -> bool:
        """Whether the next message of this turn should point to `!aisessions` (a code check is live)."""
        if session is None or session.research_hint_sent or session.research_live is None:
            return False
        try:
            return bool(session.research_live())
        except Exception:
            return False

    def _final_hint_due(self, session: AskSession | None, ticket: ResearchTicket | None) -> bool:
        """Whether the final reply should point to `!aisessions`: its code check was queued and still runs."""
        if session is not None and session.research_hint_sent:
            return False
        if ticket is None or ticket.status != "queued" or self.research_queue is None:
            return False
        return self.research_queue.get_job(ticket.job_id) is not None

    def record_job_chat(self, job_id: str | None, text: str) -> None:
        """Records a chat line sent about a research or audit job (`!aiaudit`'s acknowledgement)."""
        if self.research_queue is None:
            return
        job = self.research_queue.get_job(job_id)
        if job is not None:
            job.record_chat(text)

    def live_state(self) -> LiveState:
        """The open `!ask` turns (by transcript session id) and the queued and running research jobs."""
        ask_ids: set[str] = set()
        with self._sessions_lock:
            for entries in self._active_sessions.values():
                for session, transcript in entries:
                    if transcript is not None and session.snapshot_summary() is not None:
                        ask_ids.add(transcript.session_id)
        jobs: list[LiveJob] = []
        if self.research_queue is not None:
            for job, position in self.research_queue.live_jobs():
                jobs.append(LiveJob(
                    session_id=job.session_id,
                    mode=job.mode,
                    label=job.label,
                    position=position,
                    enqueued_at=job.enqueued_at,
                    started_at=job.started_at,
                    requesters=tuple(
                        LiveRequester(
                            channel_id=str(r.context.channel_id or ""),
                            channel_name=r.context.channel_name,
                            user_id=str(r.context.caller_user_id) if r.context.caller_user_id else None,
                            login=r.context.caller_username,
                            parent_session_id=r.parent_session_id or None,
                        )
                        for r in job.requesters
                    ),
                ))
        return LiveState(frozenset(ask_ids), tuple(jobs))

    def _remember_thread(self, session_id: str, thread_id: str) -> None:
        with self._sessions_lock:
            self._session_threads[session_id] = thread_id
            while len(self._session_threads) > SESSION_THREADS_KEPT:
                self._session_threads.popitem(last=False)

    def _remember_thread_context(self, thread_id: str, ctx: AskContext) -> None:
        """Remembers where thread `thread_id` was last asked about, for late research answers."""
        with self._sessions_lock:
            self._remember_thread_context_locked(thread_id, ctx)

    def _remember_thread_context_locked(self, thread_id: str, ctx: AskContext) -> None:
        """`_remember_thread_context` for a caller already holding `_sessions_lock`."""
        self._thread_contexts[thread_id] = ctx
        self._thread_contexts.move_to_end(thread_id)
        while len(self._thread_contexts) > SESSION_THREADS_KEPT:
            self._thread_contexts.popitem(last=False)

    def _current_context(self, ctx: AskContext, parent_session_id: str | None) -> AskContext:
        """Where the conversation `parent_session_id` belongs to is now, as a caller context.

        A conversation steered or resumed from another channel answers there.
        Falls back to `ctx` when the conversation isn't known.
        """
        if not parent_session_id:
            return ctx
        with self._sessions_lock:
            thread_id = self._session_threads.get(parent_session_id)
            current = self._thread_contexts.get(thread_id) if thread_id else None
        if current is None or self._session_key(current) != self._session_key(ctx):
            return ctx
        return current

    def live_payload(self) -> dict[str, Any]:
        """The `ai.jobs` snapshot for the site: open `!ask` turns, queued and running jobs, and resumable threads.

        A job's `thread_ids` are the conversations it belongs to: the threads of the
        `!ask` sessions that asked for it, or its own session id when nobody did
        (`!aiaudit`). `parent_session_ids` lets the site find the rest from the
        transcripts. `resumable` maps each thread a follow-up can still continue to
        the time its window closes, so the page keeps following until then. Times
        are epoch seconds.
        """
        asks: list[dict[str, str]] = []
        with self._sessions_lock:
            for entries in self._active_sessions.values():
                for session, transcript in entries:
                    if transcript is not None and session.snapshot_summary() is not None:
                        thread = str(transcript.header.get("thread_id") or transcript.session_id)
                        asks.append({"session_id": transcript.session_id, "thread_id": thread})
            threads = dict(self._session_threads)
        jobs: list[dict[str, Any]] = []
        if self.research_queue is not None:
            for job, position in self.research_queue.live_jobs():
                parents = [r.parent_session_id for r in job.requesters if r.parent_session_id]
                thread_ids = [threads[p] for p in parents if p in threads]
                if not parents or any(not r.parent_session_id for r in job.requesters):
                    thread_ids.append(job.session_id)
                jobs.append({
                    "session_id": job.session_id,
                    "thread_ids": list(dict.fromkeys(thread_ids)),
                    "parent_session_ids": list(dict.fromkeys(parents)),
                    "mode": job.mode,
                    "position": position,
                    "enqueued_at": job.enqueued_at,
                    "started_at": job.started_at,
                })
        asks.sort(key=lambda a: a["session_id"])
        resumable = getattr(self, "resumable", None)
        open_until = resumable.open_until() if resumable is not None else {}
        return {"asks": asks, "jobs": jobs, "resumable": dict(sorted(open_until.items()))}

    async def _publish_live_loop(self) -> None:
        """Publishes `ai.jobs` to the site whenever it changes (checked every `LIVE_PUBLISH_INTERVAL_S`)."""
        last: dict[str, Any] | None = None
        while True:
            try:
                if sitepush.enabled():
                    payload = self.live_payload()
                    if payload != last and sitepush.publish("ai.jobs", "all", payload):
                        last = payload
                else:
                    last = None
            except Exception:
                logger.warning("Couldn't publish the AI job state", exc_info=True)
            await asyncio.sleep(LIVE_PUBLISH_INTERVAL_S)

    def active_session_counts(self) -> dict[str, int]:
        """Open `!ask` conversations per channel key (channel id, or name when there's no id).

        A conversation counts in the channel it was last asked in.
        """
        counts: dict[str, int] = {}
        with self._sessions_lock:
            for entries in self._active_sessions.values():
                for session, _t in entries:
                    if session.snapshot_summary() is None:
                        continue
                    current = session.latest_context()
                    channel = str(current.channel_id or current.channel_name)
                    counts[channel] = counts.get(channel, 0) + 1
        return counts

    async def status(self) -> dict[str, Any]:
        """Source versions, wiki status, research jobs, budget and open conversations."""
        versions = await self.syncer.state()
        wiki_status = await self.wiki_refresher.status() if self.wiki_refresher is not None else None
        research = self.research_queue.snapshot() if self.research_queue is not None else None
        return {
            "configured": self.configured,
            "missing": self.missing_config(),
            "versions": versions,
            "wiki": wiki_status,
            "prometheus": self.prometheus is not None,
            "research": research,
            "cooldown_s": int(self.breaker.retry_after()),
            "cooldowns": self.client.cooldowns() if hasattr(self.client, "cooldowns") else {},
            "models": self.client.health_report() if hasattr(self.client, "health_report") else {},
            "sessions": self.active_session_counts(),
        }
