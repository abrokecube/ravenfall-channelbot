"""Typed settings from environment variables, and town config from channels.json.

Nothing is read at import. `get_settings()` reads the environment the first time
it is called, so `load_dotenv()` has to run before that, as it does in `main.py`.
Each variable keeps the name it has in `.env.example`.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import cache
from typing import Any, Iterable, Mapping

from .freezewatch import DEFAULT_THRESHOLD_S


class ConfigError(Exception):
    """A setting is needed but isn't set."""


def _optional_int(env: Mapping[str, str], name: str) -> int | None:
    value = env.get(name)
    return None if value is None or not value.strip() else int(value)


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    value = env.get(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


# Who has the helper accounts' data, and who sends their commands: ravenfall-multichat or this bot
MULTICHAT = "multichat"
REGISTRY = "registry"
HELPER_READS = (MULTICHAT, REGISTRY)
BOT = "bot"
HELPER_COMMANDS = (MULTICHAT, BOT)


def _choice(value: Any, choices: tuple[str, ...], default: str, name: str) -> str:
    """One of `choices`, in any case. Nothing or an empty string is the default."""
    chosen = str(value if value is not None else "").strip().lower() or default
    if chosen not in choices:
        raise ConfigError(f"{name} must be {' or '.join(choices)}, not {value!r}")
    return chosen


def _site_url(value: str | None) -> str:
    """`SITE_PUBLIC_URL` with a scheme and no trailing slash: `https://rf.borkedcube.moe`."""
    url = (value or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "https://" + url
    return url


@dataclass(frozen=True)
class Settings:
    log_level: str = "info"
    bot_command_prefix: str = "!"
    helper_command_prefix: str = "?"
    command_testing: bool = False
    disable_ravenfall_integration: bool = False

    # False leaves Twitch alone completely: no login, chat, commands or redeems
    twitch_enabled: bool = True
    twitch_app_id: str = ""
    twitch_app_secret: str | None = None
    bot_user_id: str | None = None
    owner_twitch_id: str | None = None
    owner_twitch_username: str = "abrokecube"
    ravenbot_user_id: str | None = None

    # The bot's own Kick chat (bot/kick/). Ids are Kick user ids, which can equal somebody's Twitch id
    kick_enabled: bool = False
    kick_client_id: str = ""
    kick_client_secret: str = ""
    kick_redirect_uri: str = "http://localhost:17564/kick/callback"
    kick_bot_user_id: str | None = None
    owner_kick_id: str | None = None
    # The official RavenBot's account. The @ is part of its name: "Ravenfall" is somebody else
    kick_ravenbot_username: str = "@Ravenfall"
    kick_ravenbot_user_id: str | None = None

    ravenfall_api_user: str | None = None
    ravenfall_api_pass: str | None = None

    sandboxie_start_path: str | None = None
    ravenfall_folder: str | None = None
    ravenbot_folder: str | None = None
    ravenfall_sandboxed_folder: str | None = None
    ravenfall_sandboxed_log_folder: str | None = None
    state_data_backup_retention_count: int | None = None

    private_server_host: str = "0.0.0.0"
    private_server_port: int = 8080
    rf_middleman_processor_host: str | None = None
    rf_middleman_processor_port: str | None = None

    prometheus_url: str | None = None
    multichat_command_server_host: str | None = None
    multichat_command_server_port: int | None = None
    rf_middleman_host: str | None = None
    rf_middleman_port: str | None = None
    watcher_urls: tuple[str, ...] = ("http://127.0.0.1:8110",)
    webops_url: str = "http://pc2-mobile:7102"
    beefweb_url: str | None = None
    music_url: str | None = None
    music_token: str | None = None

    pastebin_provider: str = "pastes"
    borkedbin_host: str = "https://bin.borkedcube.moe"
    borkedbin_api_key: str = ""

    max_ravenfall_total_mib: int = 10240
    max_ravenfall_mib: int = 5120
    item_values_path: str = "data/item_values.json"

    # Keep the helper accounts' characters in this bot, and compare them with multichat (bot/helpers/)
    helper_registry_enabled: bool = False
    # MULTICHAT or REGISTRY: where the bot reads the helpers' characters and stock (bot/helpers/source.py)
    helper_reads: str = "multichat"
    # What POST /helpers/command wants as its bearer token; empty refuses every request
    helper_command_token: str = ""

    # The public site (`python -m web`). An empty public URL turns the live links off.
    site_public_url: str = ""
    site_port: int = 7300
    site_push_port: int = 7301
    site_push_token: str = ""
    # Where the published `!ask` documents (`/d/<doc_id>`) live; empty for
    # `<AI_HELP_TRANSCRIPTS_DIR>/documents`.
    site_docs_dir: str = ""

    # AI help (!ask). See docs/ai-help-spec.md.
    ai_help_enabled: bool = False
    # Publish `!ask` documents on the site (`/d/<doc_id>`) instead of BorkedBin;
    # needs SITE_PUBLIC_URL.
    ai_help_site_docs_enabled: bool = True
    # One key for both. Models name their provider: go/<model> or zen/<model>.
    opencode_api_key: str = ""
    opencode_go_base_url: str = "https://opencode.ai/zen/go/v1"
    opencode_zen_base_url: str = "https://opencode.ai/zen/v1"
    ai_help_user_agent: str = "ravenfall-channelbot/1.0"
    ai_help_orchestrator_model: str = ""
    ai_help_data_model: str = ""
    ai_help_router_model: str = ""
    ai_help_researcher_model: str = ""
    ai_help_invalidator_model: str = ""
    ai_help_writer_model: str = ""
    # Streaming and fallbacks (see `bot/ai_help/client.py`).
    ai_help_streaming: bool = True
    ai_help_min_tps: float = 40.0
    ai_help_orchestrator_min_tps: float | None = None
    ai_help_data_min_tps: float | None = None
    ai_help_router_min_tps: float | None = None
    ai_help_researcher_min_tps: float | None = None
    ai_help_invalidator_min_tps: float | None = None
    ai_help_writer_min_tps: float | None = None
    ai_help_first_token_seconds: float = 20.0
    ai_help_researcher_first_token_seconds: float = 60.0
    ai_help_stream_stall_seconds: float = 20.0
    ai_help_request_total_seconds: float = 300.0
    ai_help_researcher_request_total_seconds: float = 600.0
    ai_help_slow_tps_grace_seconds: float = 8.0
    ai_help_slow_tps_max_sunk_seconds: float = 60.0
    ai_help_degraded_seconds: float = 180.0
    ai_help_kb_dir: str = ""
    ai_help_kb_auto_push: bool = False
    ai_help_wiki_enabled: bool = False
    ai_help_wiki_base_url: str = "https://www.ravenfall.stream"
    ai_help_wiki_sync_interval_minutes: int = 1440
    ai_help_ravenfall_legacy_dir: str = ""
    ai_help_ravennest_dir: str = ""
    ai_help_ravenbot_dir: str = ""
    ai_help_transcripts_dir: str = "logs/ai_help"
    ai_help_transcript_retention_days: int = 30
    ai_help_session_history_days: int = 7
    ai_help_followup_window_seconds: int = 1800
    ai_help_context_limit_tokens: int = 750_000
    ai_help_ravenfall_legacy_repo: str = "https://github.com/zerratar/Ravenfall-Legacy.git"
    ai_help_ravennest_repo: str = "https://github.com/zerratar/RavenNest.git"
    ai_help_ravenbot_repo: str = "https://github.com/zerratar/RavenBot.git"
    ai_help_legacy_sync_interval_minutes: int = 60
    ai_help_ravennest_sync_interval_minutes: int = 180
    ai_help_ravenbot_sync_interval_minutes: int = 180
    ai_help_frontend_timeout_seconds: int = 60
    ai_help_update_nudge_seconds: float = 5.0
    ai_help_compute_timeout_seconds: int = 15
    ai_help_compute_memory_mb: int = 512
    ai_help_compute_workers: int = 2
    ai_help_user_rate_limit: int = 3
    ai_help_user_rate_window_seconds: int = 60
    ai_help_channel_rate_limit: int = 5
    ai_help_channel_rate_window_seconds: int = 60
    ai_help_deep_user_cooldown_seconds: int = 300
    ai_help_deep_hourly_limit: int = 10
    ai_help_deep_daily_limit: int = 50
    ai_help_orchestrator_max_steps: int = 5
    ai_help_orchestrator_steps_per_wake: int = 3
    ai_help_orchestrator_steps_per_steer: int = 3
    ai_help_orchestrator_max_total_steps: int = 16
    ai_help_data_max_steps: int = 5
    ai_help_researcher_max_steps: int = 20
    ai_help_researcher_steps_per_steer: int = 4
    ai_help_invalidator_max_steps: int = 3
    ai_help_researcher_concurrency: int = 2
    ai_help_max_queue_depth: int = 3
    ai_help_chat_log_enabled: bool = True
    ai_help_chat_log_retention_hours: int = 24
    ai_help_chat_log_sources: str = (
        "https://logs.twitchmetrics.xyz,https://logs.zonian.dev,https://bestlogs.lurkology.com"
    )
    ai_help_chat_log_api_timeout_seconds: int = 10
    ai_help_chat_log_api_max_bytes: int = 10_485_760
    ai_help_chat_log_cache_seconds: int = 600
    ai_help_chat_log_max_days_per_query: int = 3
    ai_help_chat_log_tool_max_lines: int = 200
    ai_help_chat_log_tool_max_chars: int = 20000
    # Read-only Prometheus history for the data agent; needs PROMETHEUS_URL too.
    ai_help_prometheus_enabled: bool = True
    ai_help_prometheus_timeout_seconds: int = 10
    ai_help_prometheus_max_range_days: int = 90
    ai_help_prometheus_max_series: int = 25
    ai_help_prometheus_max_points: int = 120
    ai_help_prometheus_cache_seconds: int = 300
    ai_help_prometheus_max_bytes: int = 2_097_152
    ai_help_prometheus_allowed_prefixes: str = "rf_,rf_ext_"


    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        defaults = cls()
        watcher_urls = env.get("WATCHER_URLS")
        return cls(
            log_level=env.get("LOG_LEVEL", defaults.log_level),
            bot_command_prefix=env.get("BOT_COMMAND_PREFIX", defaults.bot_command_prefix),
            helper_command_prefix=env.get("HELPER_COMMAND_PREFIX", defaults.helper_command_prefix),
            command_testing=env.get("COMMAND_TESTING") == "1",
            disable_ravenfall_integration=env.get("DISABLE_RAVENFALL_INTEGRATION", "").lower() in ("1", "true"),
            twitch_enabled=_flag(env, "TWITCH_ENABLED", defaults.twitch_enabled),
            twitch_app_id=env.get("TWITCH_APP_ID", defaults.twitch_app_id),
            twitch_app_secret=env.get("TWITCH_APP_SECRET"),
            bot_user_id=env.get("BOT_USER_ID"),
            owner_twitch_id=env.get("OWNER_TWITCH_ID"),
            owner_twitch_username=env.get("OWNER_TWITCH_USERNAME", defaults.owner_twitch_username),
            ravenbot_user_id=env.get("RAVENBOT_USER_ID"),
            kick_enabled=_flag(env, "KICK_ENABLED", defaults.kick_enabled),
            kick_client_id=(env.get("KICK_CLIENT_ID") or "").strip(),
            kick_client_secret=(env.get("KICK_CLIENT_SECRET") or "").strip(),
            kick_redirect_uri=(env.get("KICK_REDIRECT_URI") or "").strip() or defaults.kick_redirect_uri,
            kick_bot_user_id=(env.get("KICK_BOT_USER_ID") or "").strip() or None,
            owner_kick_id=(env.get("OWNER_KICK_ID") or "").strip() or None,
            kick_ravenbot_username=(env.get("KICK_RAVENBOT_USERNAME") or "").strip() or defaults.kick_ravenbot_username,
            kick_ravenbot_user_id=(env.get("KICK_RAVENBOT_USER_ID") or "").strip() or None,
            ravenfall_api_user=env.get("RAVENFALL_API_USER"),
            ravenfall_api_pass=env.get("RAVENFALL_API_PASS"),
            sandboxie_start_path=env.get("SANDBOXIE_START_PATH"),
            ravenfall_folder=env.get("RAVENFALL_FOLDER"),
            ravenbot_folder=env.get("RAVENBOT_FOLDER"),
            ravenfall_sandboxed_folder=env.get("RAVENFALL_SANDBOXED_FOLDER"),
            ravenfall_sandboxed_log_folder=env.get("RAVENFALL_SANDBOXED_LOG_FOLDER"),
            state_data_backup_retention_count=_optional_int(env, "STATE_DATA_BACKUP_RETENTION_COUNT"),
            private_server_host=env.get("PRIVATE_SERVER_HOST", defaults.private_server_host),
            private_server_port=int(env.get("PRIVATE_SERVER_PORT", defaults.private_server_port)),
            rf_middleman_processor_host=env.get("RF_MIDDLEMAN_PROCESSOR_HOST"),
            rf_middleman_processor_port=env.get("RF_MIDDLEMAN_PROCESSOR_PORT"),
            prometheus_url=(env.get("PROMETHEUS_URL") or "").strip().rstrip("/") or None,
            multichat_command_server_host=env.get("MULTICHAT_COMMAND_SERVER_HOST"),
            multichat_command_server_port=_optional_int(env, "MULTICHAT_COMMAND_SERVER_PORT"),
            rf_middleman_host=env.get("RF_MIDDLEMAN_HOST"),
            rf_middleman_port=env.get("RF_MIDDLEMAN_PORT"),
            watcher_urls=tuple(watcher_urls.split(",")) if watcher_urls is not None else defaults.watcher_urls,
            webops_url=env.get("WEBOPS_URL", defaults.webops_url),
            beefweb_url=env.get("BEEFWEB_URL", "").strip().rstrip("/") or None,
            music_url=env.get("MUSIC_URL", "").strip().rstrip("/") or None,
            music_token=env.get("MUSIC_TOKEN", "").strip() or None,
            pastebin_provider=env.get("PASTEBIN_PROVIDER", defaults.pastebin_provider).lower(),
            borkedbin_host=env.get("BORKEDBIN_HOST", defaults.borkedbin_host).strip("/"),
            borkedbin_api_key=env.get("BORKEDBIN_API_KEY", defaults.borkedbin_api_key),
            max_ravenfall_total_mib=int(env.get("MAX_RAVENFALL_TOTAL_MIB", defaults.max_ravenfall_total_mib)),
            max_ravenfall_mib=int(env.get("MAX_RAVENFALL_MIB", defaults.max_ravenfall_mib)),
            item_values_path=env.get("ITEM_VALUES_PATH", defaults.item_values_path),
            helper_registry_enabled=_flag(env, "HELPER_REGISTRY_ENABLED", defaults.helper_registry_enabled),
            helper_reads=_choice(env.get("HELPER_READS"), HELPER_READS, defaults.helper_reads, "HELPER_READS"),
            helper_command_token=(env.get("HELPER_COMMAND_TOKEN") or "").strip(),
            site_public_url=_site_url(env.get("SITE_PUBLIC_URL")),
            site_port=int((env.get("SITE_PORT") or "").strip() or defaults.site_port),
            site_push_port=int((env.get("SITE_PUSH_PORT") or "").strip() or defaults.site_push_port),
            site_push_token=(env.get("SITE_PUSH_TOKEN") or "").strip(),
            site_docs_dir=(env.get("SITE_DOCS_DIR") or "").strip(),
            **_ai_help_from_env(env, defaults),
        )

    @property
    def site_link_base(self) -> str:
        """The public URL for chat links, scheme included: `https://rf.borkedcube.moe`."""
        return self.site_public_url

    @property
    def site_docs_path(self) -> str:
        """The folder of published `!ask` documents: `SITE_DOCS_DIR`, or `documents` in the transcripts folder."""
        return self.site_docs_dir or os.path.join(self.ai_help_transcripts_dir, "documents")

    @property
    def site_help_path(self) -> str:
        """The `!help` command list the site shows at `/help`: `help.json` in the documents folder."""
        return os.path.join(self.site_docs_path, "help.json")

    @property
    def site_items_path(self) -> str:
        """The item reference the site shows at `/items`: `items.json` in the documents folder."""
        return os.path.join(self.site_docs_path, "items.json")

    @property
    def site_docs_active(self) -> bool:
        """Whether `!ask` publishes its documents on the site rather than BorkedBin."""
        return bool(self.site_public_url and self.ai_help_site_docs_enabled)

    @property
    def has_multichat(self) -> bool:
        """Whether ravenfall-multichat's address is set."""
        return bool(self.multichat_command_server_host) and self.multichat_command_server_port is not None

    @property
    def multichat_url(self) -> str:
        if not self.has_multichat:
            raise ConfigError("MULTICHAT_COMMAND_SERVER_HOST and MULTICHAT_COMMAND_SERVER_PORT must be set")
        return f"http://{self.multichat_command_server_host}:{self.multichat_command_server_port}"

    @property
    def middleman_url(self) -> str:
        if not self.rf_middleman_host or not self.rf_middleman_port:
            raise ConfigError("RF_MIDDLEMAN_HOST and RF_MIDDLEMAN_PORT must be set")
        return f"http://{self.rf_middleman_host.rstrip('/')}:{self.rf_middleman_port}"


_AI_HELP_STR_FIELDS = (
    ("opencode_api_key", "OPENCODE_API_KEY"),
    ("opencode_go_base_url", "OPENCODE_GO_BASE_URL"),
    ("opencode_zen_base_url", "OPENCODE_ZEN_BASE_URL"),
    ("ai_help_user_agent", "AI_HELP_USER_AGENT"),
    ("ai_help_orchestrator_model", "AI_HELP_ORCHESTRATOR_MODEL"),
    ("ai_help_data_model", "AI_HELP_DATA_MODEL"),
    ("ai_help_router_model", "AI_HELP_ROUTER_MODEL"),
    ("ai_help_researcher_model", "AI_HELP_RESEARCHER_MODEL"),
    ("ai_help_invalidator_model", "AI_HELP_INVALIDATOR_MODEL"),
    ("ai_help_writer_model", "AI_HELP_WRITER_MODEL"),
    ("ai_help_kb_dir", "AI_HELP_KB_DIR"),
    ("ai_help_wiki_base_url", "AI_HELP_WIKI_BASE_URL"),
    ("ai_help_ravenfall_legacy_dir", "AI_HELP_RAVENFALL_LEGACY_DIR"),
    ("ai_help_ravennest_dir", "AI_HELP_RAVENNEST_DIR"),
    ("ai_help_ravenbot_dir", "AI_HELP_RAVENBOT_DIR"),
    ("ai_help_transcripts_dir", "AI_HELP_TRANSCRIPTS_DIR"),
    ("ai_help_chat_log_sources", "AI_HELP_CHAT_LOG_SOURCES"),
    ("ai_help_ravenfall_legacy_repo", "AI_HELP_RAVENFALL_LEGACY_REPO"),
    ("ai_help_ravennest_repo", "AI_HELP_RAVENNEST_REPO"),
    ("ai_help_ravenbot_repo", "AI_HELP_RAVENBOT_REPO"),
    ("ai_help_prometheus_allowed_prefixes", "AI_HELP_PROMETHEUS_ALLOWED_PREFIXES"),
)

_AI_HELP_INT_FIELDS = (
    ("ai_help_transcript_retention_days", "AI_HELP_TRANSCRIPT_RETENTION_DAYS"),
    ("ai_help_session_history_days", "AI_HELP_SESSION_HISTORY_DAYS"),
    ("ai_help_followup_window_seconds", "AI_HELP_FOLLOWUP_WINDOW_SECONDS"),
    ("ai_help_context_limit_tokens", "AI_HELP_CONTEXT_LIMIT_TOKENS"),
    ("ai_help_wiki_sync_interval_minutes", "AI_HELP_WIKI_SYNC_INTERVAL_MINUTES"),
    ("ai_help_legacy_sync_interval_minutes", "AI_HELP_LEGACY_SYNC_INTERVAL_MINUTES"),
    ("ai_help_ravennest_sync_interval_minutes", "AI_HELP_RAVENNEST_SYNC_INTERVAL_MINUTES"),
    ("ai_help_ravenbot_sync_interval_minutes", "AI_HELP_RAVENBOT_SYNC_INTERVAL_MINUTES"),
    ("ai_help_frontend_timeout_seconds", "AI_HELP_FRONTEND_TIMEOUT_SECONDS"),
    ("ai_help_compute_timeout_seconds", "AI_HELP_COMPUTE_TIMEOUT_SECONDS"),
    ("ai_help_compute_memory_mb", "AI_HELP_COMPUTE_MEMORY_MB"),
    ("ai_help_compute_workers", "AI_HELP_COMPUTE_WORKERS"),
    ("ai_help_user_rate_limit", "AI_HELP_USER_RATE_LIMIT"),
    ("ai_help_user_rate_window_seconds", "AI_HELP_USER_RATE_WINDOW_SECONDS"),
    ("ai_help_channel_rate_limit", "AI_HELP_CHANNEL_RATE_LIMIT"),
    ("ai_help_channel_rate_window_seconds", "AI_HELP_CHANNEL_RATE_WINDOW_SECONDS"),
    ("ai_help_deep_user_cooldown_seconds", "AI_HELP_DEEP_USER_COOLDOWN_SECONDS"),
    ("ai_help_deep_hourly_limit", "AI_HELP_DEEP_HOURLY_LIMIT"),
    ("ai_help_deep_daily_limit", "AI_HELP_DEEP_DAILY_LIMIT"),
    ("ai_help_orchestrator_max_steps", "AI_HELP_ORCHESTRATOR_MAX_STEPS"),
    ("ai_help_orchestrator_steps_per_wake", "AI_HELP_ORCHESTRATOR_STEPS_PER_WAKE"),
    ("ai_help_orchestrator_steps_per_steer", "AI_HELP_ORCHESTRATOR_STEPS_PER_STEER"),
    ("ai_help_orchestrator_max_total_steps", "AI_HELP_ORCHESTRATOR_MAX_TOTAL_STEPS"),
    ("ai_help_data_max_steps", "AI_HELP_DATA_MAX_STEPS"),
    ("ai_help_researcher_max_steps", "AI_HELP_RESEARCHER_MAX_STEPS"),
    ("ai_help_researcher_steps_per_steer", "AI_HELP_RESEARCHER_STEPS_PER_STEER"),
    ("ai_help_invalidator_max_steps", "AI_HELP_INVALIDATOR_MAX_STEPS"),
    ("ai_help_researcher_concurrency", "AI_HELP_RESEARCHER_CONCURRENCY"),
    ("ai_help_max_queue_depth", "AI_HELP_MAX_QUEUE_DEPTH"),
    ("ai_help_chat_log_retention_hours", "AI_HELP_CHAT_LOG_RETENTION_HOURS"),
    ("ai_help_chat_log_api_timeout_seconds", "AI_HELP_CHAT_LOG_API_TIMEOUT_SECONDS"),
    ("ai_help_chat_log_api_max_bytes", "AI_HELP_CHAT_LOG_API_MAX_BYTES"),
    ("ai_help_chat_log_cache_seconds", "AI_HELP_CHAT_LOG_CACHE_SECONDS"),
    ("ai_help_chat_log_max_days_per_query", "AI_HELP_CHAT_LOG_MAX_DAYS_PER_QUERY"),
    ("ai_help_chat_log_tool_max_lines", "AI_HELP_CHAT_LOG_TOOL_MAX_LINES"),
    ("ai_help_chat_log_tool_max_chars", "AI_HELP_CHAT_LOG_TOOL_MAX_CHARS"),
    ("ai_help_prometheus_timeout_seconds", "AI_HELP_PROMETHEUS_TIMEOUT_SECONDS"),
    ("ai_help_prometheus_max_range_days", "AI_HELP_PROMETHEUS_MAX_RANGE_DAYS"),
    ("ai_help_prometheus_max_series", "AI_HELP_PROMETHEUS_MAX_SERIES"),
    ("ai_help_prometheus_max_points", "AI_HELP_PROMETHEUS_MAX_POINTS"),
    ("ai_help_prometheus_cache_seconds", "AI_HELP_PROMETHEUS_CACHE_SECONDS"),
    ("ai_help_prometheus_max_bytes", "AI_HELP_PROMETHEUS_MAX_BYTES"),
)


_AI_HELP_FLOAT_FIELDS = (
    ("ai_help_update_nudge_seconds", "AI_HELP_UPDATE_NUDGE_SECONDS"),
    ("ai_help_min_tps", "AI_HELP_MIN_TPS"),
    ("ai_help_orchestrator_min_tps", "AI_HELP_ORCHESTRATOR_MIN_TPS"),
    ("ai_help_data_min_tps", "AI_HELP_DATA_MIN_TPS"),
    ("ai_help_router_min_tps", "AI_HELP_ROUTER_MIN_TPS"),
    ("ai_help_researcher_min_tps", "AI_HELP_RESEARCHER_MIN_TPS"),
    ("ai_help_invalidator_min_tps", "AI_HELP_INVALIDATOR_MIN_TPS"),
    ("ai_help_writer_min_tps", "AI_HELP_WRITER_MIN_TPS"),
    ("ai_help_first_token_seconds", "AI_HELP_FIRST_TOKEN_SECONDS"),
    ("ai_help_researcher_first_token_seconds", "AI_HELP_RESEARCHER_FIRST_TOKEN_SECONDS"),
    ("ai_help_stream_stall_seconds", "AI_HELP_STREAM_STALL_SECONDS"),
    ("ai_help_request_total_seconds", "AI_HELP_REQUEST_TOTAL_SECONDS"),
    ("ai_help_researcher_request_total_seconds", "AI_HELP_RESEARCHER_REQUEST_TOTAL_SECONDS"),
    ("ai_help_slow_tps_grace_seconds", "AI_HELP_SLOW_TPS_GRACE_SECONDS"),
    ("ai_help_slow_tps_max_sunk_seconds", "AI_HELP_SLOW_TPS_MAX_SUNK_SECONDS"),
    ("ai_help_degraded_seconds", "AI_HELP_DEGRADED_SECONDS"),
)


def _ai_help_from_env(env: Mapping[str, str], defaults: Settings) -> dict[str, Any]:
    """The AI help settings. An empty variable keeps the default."""
    values: dict[str, Any] = {
        "ai_help_enabled": _flag(env, "AI_HELP_ENABLED", defaults.ai_help_enabled),
        "ai_help_site_docs_enabled": _flag(
            env, "AI_HELP_SITE_DOCS_ENABLED", defaults.ai_help_site_docs_enabled,
        ),
        "ai_help_kb_auto_push": _flag(env, "AI_HELP_KB_AUTO_PUSH", defaults.ai_help_kb_auto_push),
        "ai_help_wiki_enabled": _flag(env, "AI_HELP_WIKI_ENABLED", defaults.ai_help_wiki_enabled),
        "ai_help_chat_log_enabled": _flag(env, "AI_HELP_CHAT_LOG_ENABLED", defaults.ai_help_chat_log_enabled),
        "ai_help_streaming": _flag(env, "AI_HELP_STREAMING", defaults.ai_help_streaming),
        "ai_help_prometheus_enabled": _flag(
            env, "AI_HELP_PROMETHEUS_ENABLED", defaults.ai_help_prometheus_enabled,
        ),
    }
    for field, name in _AI_HELP_STR_FIELDS:
        value = (env.get(name) or "").strip()
        values[field] = value or getattr(defaults, field)
    for field, name in _AI_HELP_INT_FIELDS:
        value = (env.get(name) or "").strip()
        values[field] = int(value) if value else getattr(defaults, field)
    for field, name in _AI_HELP_FLOAT_FIELDS:
        value = (env.get(name) or "").strip()
        values[field] = float(value) if value else getattr(defaults, field)
    if not values["opencode_api_key"]:
        # The name from before Zen support.
        values["opencode_api_key"] = (env.get("OPENCODE_GO_API_KEY") or "").strip()
    values["opencode_go_base_url"] = values["opencode_go_base_url"].rstrip("/")
    values["opencode_zen_base_url"] = values["opencode_zen_base_url"].rstrip("/")
    values["ai_help_wiki_base_url"] = values["ai_help_wiki_base_url"].rstrip("/")
    return values


@cache
def get_settings() -> Settings:
    """The process's settings. A test that changes the environment calls `get_settings.cache_clear()`."""
    return Settings.from_env()


# The platforms a town can stream on, and whose RavenBot it uses (bot/townlink.py)
TWITCH = "twitch"
KICK = "kick"
PLATFORMS = (TWITCH, KICK)
LOCAL = "local"  # our own RavenBot.exe, in the town's box
HOSTED = "hosted"  # the official one at ravenbot.ravenfall.stream
RAVENBOTS = (LOCAL, HOSTED)


def _platforms(value: str | list | tuple, town: str) -> tuple[str, ...]:
    names = tuple(dict.fromkeys(str(x).lower() for x in ((value,) if isinstance(value, str) else value)))
    if not names or any(name not in PLATFORMS for name in names):
        raise ConfigError(f"{town}: platforms must be one or more of {', '.join(PLATFORMS)}, not {value!r}")
    return names


def _ravenbot(value: str, town: str) -> str:
    if str(value).lower() not in RAVENBOTS:
        raise ConfigError(f"{town}: ravenbot must be {' or '.join(RAVENBOTS)}, not {value!r}")
    return str(value).lower()


def _prefixes(value: str | list | tuple) -> tuple:
    return (value,) if isinstance(value, str) else tuple(value)


@dataclass(frozen=True)
class ChannelConfig:
    """One town from channels.json. channels_example.json shows the format."""

    channel_id: str
    channel_name: str
    rf_query_url: str
    ravenbot_prefixes: tuple = ("!",)
    custom_town_msg: str = ""
    welcome_message: str = ""
    receive_global_alerts: bool = False
    sandboxie_box: str = ""
    ravenfall_start_script: str = ""
    auto_restart: bool = False
    event_notifications: bool = False
    auto_end_ravebridge: bool = True
    auto_stream_quests: bool = True
    restart_period: int = 3600
    middleman_connection_id: str = ""
    ravenfall_loc_strings_path: str | None = None
    auto_restore_raids: bool = False
    restart_timeout: int = 120
    town_level_notifications: bool = True
    channel_points_redeems: bool = False
    pause_monitoring: bool = False
    command_prefix: str = "!"
    resend_dropped_ravenbot_messages: bool = True
    clan_name: str = "hexahedrons"
    # Refund the coins auto joining raids and dungeons costs (bot/autojoinrefund.py)
    autojoin_refunds: bool = False
    # Most auto join refund coins this town pays out in any 24 hours; 0 for no limit
    autojoin_refund_daily_limit: int = 0
    # Restart the game once its typical loading freeze reaches this many seconds
    # (bot/freezewatch.py); 0 turns it off
    freeze_restart_seconds: int = DEFAULT_THRESHOLD_S
    # Where the town streams. The bot only chats on Twitch so far
    platforms: tuple[str, ...] = (TWITCH,)
    # The Kick user id of the town's channel. `channel_id` stays the town's own key everywhere
    # (credits, queue, bans, memories), also when it's the Twitch id of a town now on Kick
    kick_user_id: str = ""
    # LOCAL or HOSTED: which RavenBot the town uses, whatever its platforms
    ravenbot: str = LOCAL
    # The API of the middleman this town goes through; "" for MIDDLEMAN_URL's
    middleman_url: str = ""
    # MULTICHAT or BOT: who sends the helper accounts' commands in this town
    helper_commands: str = MULTICHAT

    @property
    def on_twitch(self) -> bool:
        return TWITCH in self.platforms

    @property
    def on_kick(self) -> bool:
        return KICK in self.platforms

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ChannelConfig:
        """Builds a town from a channels.json entry. Keys this bot doesn't know are ignored."""
        defaults = cls("", "", "")
        return cls(
            channel_id=str(raw["channel_id"]),
            channel_name=raw["channel_name"],
            rf_query_url=raw["rf_query_url"].rstrip("/"),
            ravenbot_prefixes=_prefixes(raw.get("ravenbot_prefix", defaults.ravenbot_prefixes)),
            custom_town_msg=raw.get("custom_town_msg", defaults.custom_town_msg),
            welcome_message=raw.get("welcome_message", defaults.welcome_message),
            receive_global_alerts=bool(raw.get("receive_global_alerts", defaults.receive_global_alerts)),
            sandboxie_box=raw.get("sandboxie_box", defaults.sandboxie_box),
            ravenfall_start_script=raw.get("ravenfall_start_script", defaults.ravenfall_start_script),
            auto_restart=bool(raw.get("auto_restart", defaults.auto_restart)),
            event_notifications=bool(raw.get("event_notifications", defaults.event_notifications)),
            auto_end_ravebridge=bool(raw.get("auto_end_ravebridge", defaults.auto_end_ravebridge)),
            auto_stream_quests=bool(raw.get("auto_stream_quests", defaults.auto_stream_quests)),
            restart_period=int(raw.get("restart_period", defaults.restart_period)),
            middleman_connection_id=raw.get("middleman_connection_id", defaults.middleman_connection_id),
            ravenfall_loc_strings_path=raw.get("ravenfall_loc_strings_path", defaults.ravenfall_loc_strings_path),
            auto_restore_raids=bool(raw.get("auto_restore_raids", defaults.auto_restore_raids)),
            restart_timeout=int(raw.get("restart_timeout", defaults.restart_timeout)),
            town_level_notifications=bool(raw.get("town_level_notifications", defaults.town_level_notifications)),
            channel_points_redeems=bool(raw.get("channel_points_redeems", defaults.channel_points_redeems)),
            pause_monitoring=bool(raw.get("pause_monitoring", defaults.pause_monitoring)),
            command_prefix=raw.get("command_prefix", defaults.command_prefix),
            resend_dropped_ravenbot_messages=bool(raw.get(
                "resend_dropped_ravenbot_messages", defaults.resend_dropped_ravenbot_messages)),
            clan_name=raw.get("clan_name", defaults.clan_name),
            autojoin_refunds=bool(raw.get("autojoin_refunds", defaults.autojoin_refunds)),
            autojoin_refund_daily_limit=int(raw.get(
                "autojoin_refund_daily_limit", defaults.autojoin_refund_daily_limit)),
            freeze_restart_seconds=int(raw.get("freeze_restart_seconds", defaults.freeze_restart_seconds)),
            platforms=_platforms(raw.get("platforms", defaults.platforms), raw["channel_name"]),
            kick_user_id=str(raw.get("kick_user_id") or defaults.kick_user_id).strip(),
            ravenbot=_ravenbot(raw.get("ravenbot", defaults.ravenbot), raw["channel_name"]),
            middleman_url=(raw.get("middleman_url") or defaults.middleman_url).rstrip("/"),
            helper_commands=_choice(
                raw.get("helper_commands"), HELPER_COMMANDS, defaults.helper_commands,
                f"{raw['channel_name']}: helper_commands",
            ),
        )


def load_channels(path: str = "channels.json") -> list[ChannelConfig]:
    with open(path, "r") as file:
        return [ChannelConfig.from_dict(raw) for raw in json.load(file)]


def check_helper_settings(settings: Settings, channels: Iterable[ChannelConfig]) -> None:
    """Stops the bot from starting with helper settings that can't work together.

    Raises:
        ConfigError: The registry is used but off, the bot commands helpers it reads from
            multichat, or multichat is used but its address isn't set.
    """
    channels = list(channels)
    by_bot = [c.channel_name for c in channels if c.helper_commands == BOT]
    if not settings.helper_registry_enabled:
        if settings.helper_reads == REGISTRY:
            raise ConfigError("HELPER_READS=registry needs HELPER_REGISTRY_ENABLED=1")
        if by_bot:
            raise ConfigError(f'"helper_commands": "bot" ({", ".join(by_bot)}) needs HELPER_REGISTRY_ENABLED=1')
    if by_bot and settings.helper_reads != REGISTRY:
        raise ConfigError(f'"helper_commands": "bot" ({", ".join(by_bot)}) needs HELPER_READS=registry')
    if settings.has_multichat:
        return
    others = [c.channel_name for c in channels if c.helper_commands != BOT]
    needs = ["HELPER_READS isn't registry"] if settings.helper_reads == MULTICHAT else []
    if others:
        needs.append(f'these towns in channels.json don\'t have "helper_commands": "bot": {", ".join(others)}')
    if needs:
        raise ConfigError(
            "MULTICHAT_COMMAND_SERVER_HOST and MULTICHAT_COMMAND_SERVER_PORT must be set, because "
            + " and ".join(needs)
        )
