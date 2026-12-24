"""Run with: python -m unittest tests.test_config"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from bot.config import ChannelConfig, ConfigError, Settings, check_helper_settings, get_settings, load_channels
from tests.test_channel_bugfixes import set_env


class SettingsFromEnv(unittest.TestCase):
    def test_defaults_match_the_old_getenv_calls(self):
        settings = Settings.from_env({})
        self.assertEqual(settings.bot_command_prefix, "!")
        self.assertEqual(settings.helper_command_prefix, "?")
        self.assertEqual(settings.owner_twitch_username, "abrokecube")
        self.assertEqual(settings.private_server_port, 8080)
        self.assertEqual(settings.watcher_urls, ("http://127.0.0.1:8110",))
        self.assertEqual(settings.webops_url, "http://pc2-mobile:7102")
        self.assertEqual(settings.pastebin_provider, "pastes")
        self.assertEqual(settings.max_ravenfall_total_mib, 10240)
        self.assertEqual(settings.max_ravenfall_mib, 5120)
        self.assertIsNone(settings.state_data_backup_retention_count)
        self.assertEqual(settings.ai_help_update_nudge_seconds, 5.0)
        self.assertEqual(settings.ai_help_router_model, "")
        self.assertEqual(settings.ai_help_writer_model, "")
        self.assertIsNone(settings.ai_help_writer_min_tps)
        self.assertEqual(settings.ai_help_session_history_days, 7)
        self.assertTrue(settings.ai_help_chat_log_enabled)
        self.assertEqual(settings.ai_help_chat_log_retention_hours, 24)
        self.assertIn("logs.twitchmetrics.xyz", settings.ai_help_chat_log_sources)
        self.assertEqual(settings.ai_help_orchestrator_max_steps, 5)
        self.assertEqual(settings.ai_help_orchestrator_steps_per_wake, 3)
        self.assertEqual(settings.ai_help_orchestrator_steps_per_steer, 3)
        self.assertEqual(settings.ai_help_orchestrator_max_total_steps, 16)
        self.assertEqual(settings.ai_help_data_max_steps, 5)
        self.assertEqual(settings.ai_help_researcher_max_steps, 20)
        self.assertEqual(settings.ai_help_researcher_steps_per_steer, 4)
        self.assertEqual(settings.ai_help_invalidator_max_steps, 3)

    def test_opencode_key_and_provider_urls(self):
        settings = Settings.from_env({})
        self.assertEqual(settings.opencode_go_base_url, "https://opencode.ai/zen/go/v1")
        self.assertEqual(settings.opencode_zen_base_url, "https://opencode.ai/zen/v1")
        settings = Settings.from_env({"OPENCODE_API_KEY": "new", "OPENCODE_ZEN_BASE_URL": "http://zen.example/v1/"})
        self.assertEqual(settings.opencode_api_key, "new")
        self.assertEqual(settings.opencode_zen_base_url, "http://zen.example/v1")
        # The key's name from before Zen support still works.
        self.assertEqual(Settings.from_env({"OPENCODE_GO_API_KEY": "old"}).opencode_api_key, "old")
        both = Settings.from_env({"OPENCODE_API_KEY": "new", "OPENCODE_GO_API_KEY": "old"})
        self.assertEqual(both.opencode_api_key, "new")

    def test_values_keep_their_env_names(self):
        settings = Settings.from_env({
            "BOT_USER_ID": "1",
            "PRIVATE_SERVER_PORT": "7110",
            "STATE_DATA_BACKUP_RETENTION_COUNT": "100",
            "WATCHER_URLS": "http://a:1,http://b:2",
            "PASTEBIN_PROVIDER": "BorkedBin",
            "BORKEDBIN_HOST": "https://bin.example/",
            "AI_HELP_UPDATE_NUDGE_SECONDS": "7.5",
            "AI_HELP_ROUTER_MODEL": "tiny-router#low",
            "AI_HELP_WRITER_MODEL": "go/gpt-6-luna#low",
            "AI_HELP_WRITER_MIN_TPS": "55.5",
            "AI_HELP_SESSION_HISTORY_DAYS": "14",
            "AI_HELP_CHAT_LOG_ENABLED": "0",
            "AI_HELP_CHAT_LOG_RETENTION_HOURS": "12",
            "AI_HELP_CHAT_LOG_SOURCES": "https://one.example,https://two.example",
            "AI_HELP_ORCHESTRATOR_MAX_STEPS": "7",
            "AI_HELP_ORCHESTRATOR_STEPS_PER_WAKE": "4",
            "AI_HELP_ORCHESTRATOR_STEPS_PER_STEER": "5",
            "AI_HELP_ORCHESTRATOR_MAX_TOTAL_STEPS": "20",
            "AI_HELP_DATA_MAX_STEPS": "8",
            "AI_HELP_RESEARCHER_MAX_STEPS": "25",
            "AI_HELP_RESEARCHER_STEPS_PER_STEER": "6",
            "AI_HELP_INVALIDATOR_MAX_STEPS": "9",
        })
        self.assertEqual(settings.bot_user_id, "1")
        self.assertEqual(settings.private_server_port, 7110)
        self.assertEqual(settings.state_data_backup_retention_count, 100)
        self.assertEqual(settings.watcher_urls, ("http://a:1", "http://b:2"))
        self.assertEqual(settings.pastebin_provider, "borkedbin")
        self.assertEqual(settings.borkedbin_host, "https://bin.example")
        self.assertEqual(settings.ai_help_update_nudge_seconds, 7.5)
        self.assertEqual(settings.ai_help_router_model, "tiny-router#low")
        self.assertEqual(settings.ai_help_writer_model, "go/gpt-6-luna#low")
        self.assertEqual(settings.ai_help_writer_min_tps, 55.5)
        self.assertEqual(settings.ai_help_session_history_days, 14)
        self.assertFalse(settings.ai_help_chat_log_enabled)
        self.assertEqual(settings.ai_help_chat_log_retention_hours, 12)
        self.assertEqual(settings.ai_help_chat_log_sources, "https://one.example,https://two.example")
        self.assertEqual(settings.ai_help_orchestrator_max_steps, 7)
        self.assertEqual(settings.ai_help_orchestrator_steps_per_wake, 4)
        self.assertEqual(settings.ai_help_orchestrator_steps_per_steer, 5)
        self.assertEqual(settings.ai_help_orchestrator_max_total_steps, 20)
        self.assertEqual(settings.ai_help_data_max_steps, 8)
        self.assertEqual(settings.ai_help_researcher_max_steps, 25)
        self.assertEqual(settings.ai_help_researcher_steps_per_steer, 6)
        self.assertEqual(settings.ai_help_invalidator_max_steps, 9)
        self.assertEqual(Settings.from_env({"AI_HELP_UPDATE_NUDGE_SECONDS": "0"}).ai_help_update_nudge_seconds, 0.0)

    def test_prometheus_url_is_normalized(self):
        self.assertIsNone(Settings.from_env({}).prometheus_url)
        self.assertIsNone(Settings.from_env({"PROMETHEUS_URL": "  "}).prometheus_url)
        self.assertEqual(
            Settings.from_env({"PROMETHEUS_URL": " http://127.0.0.1:9090// "}).prometheus_url,
            "http://127.0.0.1:9090",
        )

    def test_ai_help_prometheus_settings(self):
        defaults = Settings.from_env({})
        self.assertTrue(defaults.ai_help_prometheus_enabled)
        self.assertEqual(defaults.ai_help_prometheus_timeout_seconds, 10)
        self.assertEqual(defaults.ai_help_prometheus_max_range_days, 90)
        self.assertEqual(defaults.ai_help_prometheus_max_series, 25)
        self.assertEqual(defaults.ai_help_prometheus_max_points, 120)
        self.assertEqual(defaults.ai_help_prometheus_cache_seconds, 300)
        self.assertEqual(defaults.ai_help_prometheus_max_bytes, 2_097_152)
        self.assertEqual(defaults.ai_help_prometheus_allowed_prefixes, "rf_,rf_ext_")
        custom = Settings.from_env({
            "AI_HELP_PROMETHEUS_ENABLED": "false",
            "AI_HELP_PROMETHEUS_TIMEOUT_SECONDS": "5",
            "AI_HELP_PROMETHEUS_MAX_RANGE_DAYS": "30",
            "AI_HELP_PROMETHEUS_MAX_SERIES": "10",
            "AI_HELP_PROMETHEUS_MAX_POINTS": "60",
            "AI_HELP_PROMETHEUS_CACHE_SECONDS": "0",
            "AI_HELP_PROMETHEUS_MAX_BYTES": "1024",
            "AI_HELP_PROMETHEUS_ALLOWED_PREFIXES": "rf_",
        })
        self.assertFalse(custom.ai_help_prometheus_enabled)
        self.assertEqual(custom.ai_help_prometheus_timeout_seconds, 5)
        self.assertEqual(custom.ai_help_prometheus_max_range_days, 30)
        self.assertEqual(custom.ai_help_prometheus_max_series, 10)
        self.assertEqual(custom.ai_help_prometheus_max_points, 60)
        self.assertEqual(custom.ai_help_prometheus_cache_seconds, 0)
        self.assertEqual(custom.ai_help_prometheus_max_bytes, 1024)
        self.assertEqual(custom.ai_help_prometheus_allowed_prefixes, "rf_")
        # An empty variable keeps the default.
        self.assertEqual(
            Settings.from_env({"AI_HELP_PROMETHEUS_ALLOWED_PREFIXES": ""}).ai_help_prometheus_allowed_prefixes,
            "rf_,rf_ext_",
        )

    def test_command_prefixes_have_their_own_env_names(self):
        settings = Settings.from_env({
            "BOT_COMMAND_PREFIX": "!",
            "HELPER_COMMAND_PREFIX": "?",
        })
        self.assertEqual(settings.bot_command_prefix, "!")
        self.assertEqual(settings.helper_command_prefix, "?")
        self.assertEqual(
            Settings.from_env({"HELPER_COMMAND_PREFIX": ";"}).helper_command_prefix, ";"
        )

    def test_flags(self):
        for value, expected in (("1", True), ("true", True), ("TRUE", True), ("0", False), ("", False)):
            with self.subTest(value):
                settings = Settings.from_env({"DISABLE_RAVENFALL_INTEGRATION": value})
                self.assertIs(settings.disable_ravenfall_integration, expected)
        self.assertTrue(Settings.from_env({"COMMAND_TESTING": "1"}).command_testing)
        self.assertFalse(Settings.from_env({"COMMAND_TESTING": "true"}).command_testing)

    def test_service_urls(self):
        settings = Settings.from_env({
            "MULTICHAT_COMMAND_SERVER_HOST": "pc3-server",
            "MULTICHAT_COMMAND_SERVER_PORT": "7200",
            "RF_MIDDLEMAN_HOST": "pc3-server/",
            "RF_MIDDLEMAN_PORT": "7101",
        })
        self.assertEqual(settings.multichat_url, "http://pc3-server:7200")
        self.assertEqual(settings.middleman_url, "http://pc3-server:7101")

    def test_service_urls_need_host_and_port(self):
        settings = Settings.from_env({"MULTICHAT_COMMAND_SERVER_HOST": "a", "RF_MIDDLEMAN_PORT": "1"})
        with self.assertRaises(ConfigError):
            settings.multichat_url
        with self.assertRaises(ConfigError):
            settings.middleman_url

    def test_settings_are_cached_until_cleared(self):
        set_env(self, OWNER_TWITCH_USERNAME="first")
        self.assertEqual(get_settings().owner_twitch_username, "first")
        os.environ["OWNER_TWITCH_USERNAME"] = "second"
        self.assertEqual(get_settings().owner_twitch_username, "first")
        get_settings.cache_clear()
        self.assertEqual(get_settings().owner_twitch_username, "second")


class HelperSwitches(unittest.TestCase):
    MULTICHAT = {"MULTICHAT_COMMAND_SERVER_HOST": "host", "MULTICHAT_COMMAND_SERVER_PORT": "7200"}
    REGISTRY = {"HELPER_REGISTRY_ENABLED": "1", "HELPER_READS": "registry"}

    def check(self, env, *commands):
        channels = [
            ChannelConfig.from_dict({
                "channel_id": str(i), "channel_name": f"town{i}", "rf_query_url": "http://x", "helper_commands": c,
            })
            for i, c in enumerate(commands)
        ]
        check_helper_settings(Settings.from_env(env), channels)

    def test_values(self):
        settings = Settings.from_env({})
        self.assertEqual((settings.helper_reads, settings.helper_command_token), ("multichat", ""))
        self.assertFalse(settings.has_multichat)
        settings = Settings.from_env({"HELPER_READS": " Registry ", "HELPER_COMMAND_TOKEN": " t ", **self.MULTICHAT})
        self.assertEqual((settings.helper_reads, settings.helper_command_token), ("registry", "t"))
        self.assertTrue(settings.has_multichat)
        self.assertEqual(Settings.from_env({"HELPER_READS": ""}).helper_reads, "multichat")
        with self.assertRaisesRegex(ConfigError, "HELPER_READS"):
            Settings.from_env({"HELPER_READS": "both"})
        with self.assertRaisesRegex(ConfigError, "town0.*helper_commands"):
            self.check({}, "bots")

    def test_multichat_needs_its_address_as_before(self):
        self.check(self.MULTICHAT, None, "multichat")
        with self.assertRaisesRegex(ConfigError, "MULTICHAT_COMMAND_SERVER_HOST"):
            self.check({}, "multichat")

    def test_the_registry_has_to_be_on_to_be_used(self):
        with self.assertRaisesRegex(ConfigError, "HELPER_REGISTRY_ENABLED"):
            self.check({**self.MULTICHAT, "HELPER_READS": "registry"}, "multichat")
        with self.assertRaisesRegex(ConfigError, "town1.*HELPER_REGISTRY_ENABLED"):
            self.check(self.MULTICHAT, "multichat", "bot")

    def test_a_town_of_the_bot_needs_the_registry_reads(self):
        with self.assertRaisesRegex(ConfigError, "town1.*HELPER_READS=registry"):
            self.check({**self.MULTICHAT, "HELPER_REGISTRY_ENABLED": "1"}, "multichat", "bot")

    def test_no_multichat_address_only_when_nothing_uses_it(self):
        self.check(self.REGISTRY, "bot", "bot")
        self.check({**self.REGISTRY, **self.MULTICHAT}, "bot", "multichat")
        for env, commands in (
            (self.REGISTRY, ("bot", "multichat")),
            ({"HELPER_REGISTRY_ENABLED": "1"}, ("multichat", "multichat")),
        ):
            with self.subTest(env=env), self.assertRaisesRegex(ConfigError, "MULTICHAT_COMMAND_SERVER_HOST"):
                self.check(env, *commands)


class Imports(unittest.TestCase):
    def test_bot_modules_import_without_any_settings(self):
        names = (
            "MULTICHAT_COMMAND_SERVER_HOST", "MULTICHAT_COMMAND_SERVER_PORT",
            "RF_MIDDLEMAN_HOST", "RF_MIDDLEMAN_PORT",
        )
        env = {key: value for key, value in os.environ.items() if key not in names}
        code = (
            "import bot.config, bot.middleman, bot.multichat_command, bot.ravenfallchannel, bot.ravenfallmanager\n"
            "assert bot.config.get_settings.cache_info().currsize == 0, 'settings were read at import'\n"
        )
        result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class Channels(unittest.TestCase):
    def test_required_keys_only(self):
        config = ChannelConfig.from_dict({"channel_id": 123, "channel_name": "Town", "rf_query_url": "http://a/b//"})
        self.assertEqual(config.channel_id, "123")
        self.assertEqual(config.channel_name, "Town")
        self.assertEqual(config.rf_query_url, "http://a/b")
        self.assertEqual(config.ravenbot_prefixes, ("!",))
        self.assertEqual(config.restart_period, 3600)
        self.assertEqual(config.restart_timeout, 120)
        self.assertIs(config.auto_restart, False)
        self.assertIs(config.auto_end_ravebridge, True)
        self.assertIs(config.town_level_notifications, True)
        self.assertIs(config.auto_stream_quests, True)
        self.assertIs(config.channel_points_redeems, False)
        self.assertIsNone(config.ravenfall_loc_strings_path)
        self.assertEqual(config.command_prefix, "!")
        self.assertEqual(config.clan_name, "hexahedrons")
        self.assertIs(config.autojoin_refunds, False)
        self.assertEqual(config.autojoin_refund_daily_limit, 0)
        self.assertEqual(config.freeze_restart_seconds, 25)

    def test_freeze_restarts_can_be_turned_off(self):
        config = ChannelConfig.from_dict({
            "channel_id": "1", "channel_name": "town", "rf_query_url": "http://a", "freeze_restart_seconds": 0,
        })
        self.assertEqual(config.freeze_restart_seconds, 0)

    def test_clan_name(self):
        config = ChannelConfig.from_dict({
            "channel_id": "1", "channel_name": "town", "rf_query_url": "http://a", "clan_name": "cubes",
        })
        self.assertEqual(config.clan_name, "cubes")

    def test_autojoin_refunds(self):
        config = ChannelConfig.from_dict({
            "channel_id": "1", "channel_name": "town", "rf_query_url": "http://a",
            "autojoin_refunds": True, "autojoin_refund_daily_limit": 5000000,
        })
        self.assertIs(config.autojoin_refunds, True)
        self.assertEqual(config.autojoin_refund_daily_limit, 5_000_000)

    def test_missing_required_key(self):
        with self.assertRaises(KeyError):
            ChannelConfig.from_dict({"channel_id": "1", "channel_name": "town"})

    def test_prefix_forms(self):
        base = {"channel_id": "1", "channel_name": "town", "rf_query_url": "http://a"}
        for prefix, expected in (("!", ("!",)), (["!", "?"], ("!", "?")), (("!",), ("!",))):
            with self.subTest(prefix):
                config = ChannelConfig.from_dict({**base, "ravenbot_prefix": prefix})
                self.assertEqual(config.ravenbot_prefixes, expected)

    def test_unknown_keys_are_ignored(self):
        config = ChannelConfig.from_dict({
            "channel_id": "1", "channel_name": "town", "rf_query_url": "http://a", "something_new": True,
        })
        self.assertFalse(hasattr(config, "something_new"))

    def test_example_file_loads(self):
        channels = load_channels("channels_example.json")
        raw = json.loads(Path("channels_example.json").read_text())
        self.assertEqual(len(channels), len(raw))
        self.assertEqual(channels[0].channel_name, raw[0]["channel_name"])
        self.assertEqual(channels[0].restart_period, raw[0]["restart_period"])
        self.assertTrue(channels[0].channel_points_redeems)

    def test_load_channels_reads_the_given_path(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "channels.json"
            path.write_text(json.dumps([{"channel_id": "1", "channel_name": "a", "rf_query_url": "http://a"}]))
            self.assertEqual([x.channel_id for x in load_channels(str(path))], ["1"])
