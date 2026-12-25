# ravenfall-channelbot

Twitch bot that runs Ravenfall towns: it watches each town's RavenBot and game
process, restarts them when they stall, updates the game, translates and
filters game messages through the middleman, and runs a credit economy and a
scroll queue. Python 3.13, asyncio, SQLAlchemy async over `data.db`.

## Running the tests

From the repo root, with a timeout of at least 300000 ms (the suite takes
about 125 seconds):

```bash
PYTHONDONTWRITEBYTECODE=1 uv run --no-sync python -m unittest discover -s tests -p "test_*.py"
```

Use `-s tests` without `-t .`: `tests` is not a package. In a worktree with no
`.venv`, add
`UV_PROJECT_ENVIRONMENT="../../../.venv"` to use the main checkout's.

## Where things live

| Path | What |
| --- | --- |
| `main.py` | Entry point: logging, cog registration, `run()` |
| `bot/ravenfallmanager.py` | `RFChannelManager`: all towns, global routines, processor routing, memory and item monitors |
| `bot/ravenfallchannel.py` | `RFChannel`: one town. Message handling, watchdog, restarts, scroll queue, auto raids |
| `bot/ravenfallrestarttask.py` | `RFRestartTask`: countdown, event pausing, `RestartReason` |
| `bot/ravenfallupdater.py` | `RFGameUpdater`: game and RavenBot updates |
| `bot/freezewatch.py` | When a town's loading freezes (measured by `TownQuery`) call for a `LONG_FREEZES` restart: the median of the last 5 at the town's `freeze_restart_seconds` (25 s) after 3 h 10 min up, and `RushStops`, the `!tower rush stop`s the bot says in chat while that restart waits |
| `bot/ravenfallshutdown.py` | `RFTownShutdown`: stop and start towns |
| `bot/twitchconnection.py` | `TwitchConnection`: everything of Twitch's (logins, chat, redeems), started in the background after the towns, which run without it. `TWITCH_ENABLED=0` switches it off. Sets `global_ctx.bot_twitch`, `global_ctx.twitch_chat` and `manager.chat`, all None while chat isn't connected |
| `bot/kick/` | The bot's own Kick connection ([docs/kick.md](docs/kick.md)), off unless `KICK_ENABLED=1`: `KickConnection` (`global_ctx.kick`) has each town channel's login, `send()` from any loop, the chat subscriptions and `add_listener()`. `can_chat()` says whether the bot can take part in a town's Kick chat. `KickEventSource` (`bot/commands/event_sources.py`) runs commands from it. `rewards.py`: `KickRewards` (`global_ctx.kick_rewards`), channel rewards: each redemption is handled once, then accepted or refunded (states in `database/kick_rewards.py`, the standard set in `data/kick_rewards.yaml`, made with `!createrewards`) |
| `bot/chatmessage.py` | `TownMessage`: a chat message from either platform, as `RFChannel` handles it |
| `bot/chatplayer.py` | Which of a town's players a chatter is: `player_of`, `game_player`, `named_player` |
| `bot/identity.py` | `Identities` (`manager.identities`), the only place that turns a Kick id into a user id: the Twitch id their Ravenfall account is linked to, or the negative of the Kick id. Storage, and merging when somebody links later, are in `database/identity.py`. Also `is_owner`/`is_bot` by platform |
| `bot/creditlocks.py` | `credit_locks`: per-user locks held while credits are spent, which work across event loops and follow merges |
| `bot/messageprocessor.py` | Websocket server the middleman forwards each message to |
| `bot/config.py` | `get_settings()` for environment variables, `ChannelConfig` and `load_channels()` for `channels.json` |
| `bot/clients/` | The shared HTTP sessions (`session.py`: `get_session()`, and `get_keepalive_session()` for Prometheus and GitHub), the game query client (`query.py`), `music.py` (borkedstream-music's `/now` for `!np`, the stream named after the channel; `beefweb.py`, foobar2000, where it has none), and `townquery.py`'s `TownQuery`: each town's queries, shared, cached, sent one at a time, with backoff (`RFChannel.game_query`; every query goes through it) |
| `bot/helpers/` | The owner's helper accounts, replacing ravenfall-multichat ([docs/multichat-retirement-plan.md](docs/multichat-retirement-plan.md)): `registry.py` (`HelperRegistry`, `manager.helpers`: accounts, each character's last known town, stock, uses; `StockUnknown` is never 0), `refresh.py` (reads RavenNest and the towns' `players` rows, desync), `compare.py` (differences from multichat, in `helpers.log`), `source.py` (`manager.helper_source`: every read of the helpers' characters, items, coins, scrolls and desync, from multichat or the registry by `HELPER_READS`), `actions.py` (`HelperActions`, `manager.helper_actions`: scrolls, joins, leaves, sailing and `?say` sent to the game as the helpers; the only place that builds a helper's sender; never sends twice what may have worked), `commands.py` (the checks and `?` commands that chat and `bot/server.py` share). The registry and actions are off (None) unless `HELPER_REGISTRY_ENABLED=1`; each town's `helper_commands` in `channels.json` (`multichat`, the default, or `bot`) says who commands its helpers |
| `bot/server.py` | The private HTTP server, on the main loop: `/metrics`, `GET /helpers/towns` (desync and item counts, for borkedstream-server) and `POST /helpers/command` (`?` commands from ravenfall-dashboard, with `HELPER_COMMAND_TOKEN`) |
| `bot/townlink.py` | `TownLink` (`RFChannel.link`): the only place that knows which end of the middleman is the game and which is RavenBot. Sends to either, reads `MessageMetadata.source` as an `Origin`, and fits stored Twitch senders to a Kick town |
| `bot/middleman.py`, `bot/multichat_command.py` | HTTP clients for the middleman and ravenfall-multichat, on the shared session |
| `bot/gameio.py` | Game I/O helpers (`send_ravenfall`, `wait_for_message`, `get_sender_str`, `wait_while_dungeon_prepares`), `RavenfallResponse`, and item-send exceptions (`GameTimeoutError`, etc.) |
| `bot/gamecommands/` | The `!control` translation layer: `translate()` turns chat text into the game message RavenBot would send, behind the allowlist in `table.py` (per-form states in `handlers.py`) |
| `bot/gamelogs.py` | A town's game logs (`ravenfall.log`, `Player.log`) in its sandbox, read for `!rflogs` |
| `bot/gifting.py` | Stock queries, inventory checks (`query_player_item_count`, `verify_gift`), per-town gift locks (`gift_lock`), and gifting helpers (`gift_once`, `send_items`, `send_coins`) |
| `bot/ravenfallloc.py`, `data/definitions.yaml` | Game string identification and translation |
| `bot/questexp.py` | The `expPercent` translation argument: a quest reward's exp as a share of the player's level |
| `bot/streamquests.py` | Reads stream quest offers and picks the one a town is most likely to finish |
| `bot/playerlist.py` | `!playerlist` (`!players`): the fixed-width text paste (columns, sorting, grouping, notes, the tower line) and `build_player_payload`, the same table as JSON for the site's `/p/<town>`, both built from fetched query rows so they run without a game |
| `bot/playerfeed.py` | `PlayerFeed`: polls each town someone has open at `/p/<town>` every 10 s (the site's `players` demand, which wakes it at once) and publishes its payload on the `players` push topic |
| `bot/playerseries.py` | The player graphs' Prometheus queries (coins/h, kills/min, rested time and total level in `player_query`, each player's levels gained in the last day in `query_levels_gained`; EXP from the `session_player:rf_player_stat_experience:rate30s` recording rule when it covers the range; each player's state for the graphs' event strip from `session_player:rf_player_place:code`, see `docs/prometheus/player-state-rules.yml`), the town's own graphs (`query_town`: players, EXP/h, where its players are, EXP by skill, its events as `TOWN_EVENTS` codes (a tower boss countdown or fight, not players on the floors, and v0.9.8.4a pirate raids among them), repeated in `players.js`, and the global multiplier, `mult`, whose changes the page marks on the EXP graphs and, on hover, the player graphs) and `SeriesCache`, which refreshes a town's graphs a few steps at a time |
| `bot/commands/` | Command framework: events, dispatchers, listeners, decorators, checks, converters, and `bans.py` (`CommandBans`: the one ban list for every `!` and `?` command, checked in the dispatcher; `!control ban` and `!aiban` write to it. Work done outside the dispatcher must ask `is_banned`) |
| `bot/cogs/` | Commands and redeems. `redeem_rf.py` holds credits, the scroll commands and `!stock` (`!stock all` links `/items`, `!stock all --paste` uploads the old paste), `exchange.py` the `!exchange` item exchange, `loot.py` `!loot` (from the loot log; the game never gets `get_loot`), `tower_vote.py` `!towerrushstop` and `!towerrestart` (chat votes in place of the game's `!tower rush stop` and `!tower close`, whose `tower_command` the game never gets; `bot/towervote.py` holds the votes), `autojoin_refund.py` `!autorefund` (auto join refunds), `control.py` the `!control` command and kill switch, `command_bans.py` `!cmdban`, `!cmdunban` and `!cmdbans`, `helpers.py` `!helper` (`add`, `remove`, `list`, `join`, `leave`) and, only in towns whose helpers the bot commands, `?say`, `?sailall`, `?raidall`, `?joinall`, `?resync` and `?towndesync`, `game.py` the admin commands, `ai_help.py` the `!ask`, `!aisessions`/`!aisession` and AI help mod commands. `helper/` holds the ported ravenhelper-bot commands (`characters.py` and its `character_format.py`, `items.py` and its `itemsearch.py`, `market.py`, `raveninfo.py`, `reminders.py`, `smalltalk.py`, `text.py`) |
| `bot/ai_help/` | `!ask` AI help system: `service.py`, `chat_transcript.py` (`!aisessions` conversations and paste, built from the transcripts), `history_pages.py` (`HistoryStore`: each `!aisessions` filter under a random id, `<docs>/history/<id>.json`), `memory_pages.py` (`MemoryPages`: each scope's memories as `<docs>/memories/<id>.json`, rewritten when they change), `user_prefs.py` (`UserPreferenceStore`: each chatter's own preferences, like pronouns or timezone, in `ai_help_user_preferences` (`AiHelpUserPreference`), apart from stream memories, keyed by Twitch user id across channels; the `user_pref_set`/`user_pref_delete` tools and the fenced prompt blocks; `!aiprefs` and `!aiforgetpref` in `bot/cogs/ai_help.py`), `document.py` (the shared draft document with its widgets, the `document` and `document_widget` tools, and publishing), `doc_store.py` (`DocumentStore`: documents published on the site, `<doc_id>.json` in `SITE_DOCS_DIR`, and every earlier revision as `versions/<doc_id>/<n>.json`, never deleted automatically), `doc_markdown.py` (the documents' Markdown parser, shared by the bot and the site: each heading's 4-character anchor, `#k3fa`, from a hash of its text, which models link as `{{document_url#k3fa}}`, and each block's `data-h` hash, which marks what changed), `orchestrator.py`, `data_agent.py`, `researcher.py`, `resumable.py`, `compaction.py`, `kb.py`, `prometheus.py` (read-only `rf_`/`rf_ext_` metric history for the data agent: `prometheus_metrics`, `prometheus_query`), `sandbox.py`, `sync.py`, `invalidator.py`, `memory.py`, `history.py`, `chatlog.py`, `client.py`, `sanitize.py`, `transcript.py`, `wiki/` (Ravenfall wiki and `/news` post dumper, refresher, and read-only `WikiStore`), and `scripting/` (the `compute` tool's script interpreter and its worker processes) |
| `bot/eventinfo.py` | The current v0.9.8 gate and break of a town, read from the game's announcements (the queries don't describe them), and the `GATE`/`BREAK` event text and notifications; the `tower`, `ravebridge` and v0.9.8.4a `mangrove` (banana island pirates and treasure) texts for `!event` |
| `bot/chatbursts.py` | `ChatBursts`: combines bursts of similar game messages (pet eggs, achievements, item drops, ferry arrivals, repeated announcements) into one chat line, or a summary and a Markdown paste |
| `bot/helppage.py` | The `!help` command list as `help.json` (`HelpPage`, `save_help`, `load_help`): `HelpCog.publish_site_help()` saves it in the documents folder and the site shows it at `/help` |
| `bot/itemref.py` | The item reference for the site's `/items`: every item's definition (stats, effects, requirements, recipe, `used_in`, drops, vendor prices) and credit price, packed into `items.json` in the documents folder (`site_items_path`); its keys are in the module docstring. `keep_item_reference` saves it when it changes (checked every 5 min), `?fetchitems` at once. `item_group` is the category `!stock all --paste` and the page share. The design's mockup is in `docs/mockups/` |
| `bot/itempictures.py` | The pictures on `/items`: downloaded from the public RavenNest repository on GitHub (one file list a day, then only new or changed files), shrunk with Pillow to 80 and 256 px WebP files in `item-images/` next to `items.json`, named by their git hash. `items.json` has each item's as `im`; the site serves them at `/items/img/<id>-<size>.webp`, cached for good and outside the per-IP request limit |
| `bot/stockfeed.py` | `StockFeed`: every town's stock counts and coins from `manager.helper_source` (never a game query), read every 45 s while the site demands `stock` `all` (someone has `/items` open) and published on the `stock` topic per town, with `partial` while some helpers there haven't been read |
| `bot/viewerlookup.py` | Who is viewing `/items`: a login's characters (levels, worn gear, inventory) from RavenNest, never a game query, cached a minute (`ViewerLookup`); credits only with `k`, the 8-character key `!stock all` signs for its asker's login, good for 24 to 30 hours (`sign_viewer_key`, from `SITE_PUSH_TOKEN`; its format is also checked in `web/app.py`). Answers the site's `lookup` lines (push protocol 4) |
| `bot/sitepush.py` | The bot's push channel to the public site: `publish(topic, key, payload)` from any thread, one sender task on the main loop (topics `ai.jobs`, `players`, `players.towns`, `players.history`, `stock`), and `demand(topic)`, the keys the site's viewers are watching, with `add_demand_listener()` to hear it change, and (protocol 4) the site's `lookup` lines, answered by `set_lookup_handler()`'s handler as `lookup.reply` |
| `web/` | The public site, `python -m web`, its own process (watchdog entry `ravenfall-site`, `site.pid`): live `!ask` conversations at `rf.borkedcube.moe/s/<thread_id>` behind a Cloudflare Tunnel. `app.py` (pages, limits), `livesocket.py` (the live pages' WebSockets: JSON messages, the ping the page must answer, close codes), `push.py` (the push listener), `kick.py` (`POST /kick/webhook`: checks Kick's signature and passes events to the bot), `index.py` (thread id → transcript files), `conversations.py` (views and the shared watchers), `convo_render.py` (conversations as HTML, with collapsible tool runs and steps, and a tab per subagent on `/s/` (`agent_tabs`), and `read_step`/`step_detail_html` for a step's arguments and result, shared by `/s/` and `/h/`), `history.py` (the `!aisessions` page at `/h/<id>`, live for a day), `memories.py` (the `!aimemories` page at `/m/<id>`, read on each request), `pages.py` (the page shell), `help_render.py` (the bot's command list at `/help` and `/help/all`), `items.py` (the item reference at `/items` and `/items/<slug>`, the same page with that item's window open (not a `<dialog>`: an open one swallows Firefox for Android's back gesture); live updates patch the page in place, keeping the scroll and what's typed; and the bot's `items.json` gzipped at `/items/data.json?v=<hash>`, and `StockHub`, each town's stock on the `/items/events` socket), `players.py` (each town's live player list at `/p/<town>`, with links to the bot's other towns under the title (carrying the page's view), a rank bar above the table settings (the town's average combat level and its gate and break ranks, `header.rank` from `playerlist.gate_rank_summary`), the banana island in the header, always (`header.mangrove`: its pirate raid and treasure hunt, or a quiet line with the banana pile) and the town's graphs below it on a range of their own (`?town_range=`): `PlayerHub`, the page), `playerdelta.py` (what `/p/` viewers are sent: the slim format for pages on protocol 3, with packed graphs and row deltas and the town's graphs as `town_graphs` and `town_graphs_delta`, and the legacy one for older pages, without the town's graphs), `doc_render.py` (`!ask` documents at `/d/<doc_id>`: GitHub-flavored Markdown, math, Mermaid, charts and sandboxed widget pages; earlier revisions at `/d/<doc_id>/v/<n>`, the changes between two at `/d/<doc_id>/diff/<a>..<b>` (`?view=source` for a line diff), the list at `/d/<doc_id>/history`, and `/d/<doc_id>/anchor/<anchor>` to find a renamed or removed section), `static/` (styled after BorkedBin; `doc.css`/`doc.js` for documents (section highlights, and the blocks changed since the reader's last visit, from hashes kept in localStorage), `help.css`/`help.js` for `/help`, `items.css`/`items.js` for `/items` (the whole page is built in the browser from the item file, as a grid of pictures with a hover card (the default), a list, or tiers; the tiers view shows one gear set at a time, the metals or a class line, read from the material number: a new class line in the game goes at the end of `LINES` and in `ravenpy`'s `ItemMaterials`), `players.css`/`players.js` for `/p/<town>`, `conv.js` (local times, the `/h/` filters), `socket.js` (`rfSocket`: the live pages' WebSocket, pongs, reconnects, and a reconnect after 45 s of silence), `live.js`/`history.js` for the live `/s/` and `/h/` pages, `tabs.js` for the `/s/` subagent tabs, `vendor/` for KaTeX, Mermaid and Chart.js, see `VERSIONS.txt`) |
| `bot/ravenbotfallback.py` | Posts the game messages RavenBot drops at its chat limit: pending messages from `handle_processor_message`, cleared by RavenBot's chat (`RAVENBOT_USER_ID`) |
| `bot/lootlog.py` | The loot log: 30 days of every player's loot as announced in chat (`loot_records`), recorded from drop bursts (`ChatBursts.on_drops`) and one-player messages by each town's `LootRecorder`; `!loot`'s filter, reply and paste, `parse_reward`, the hourly purge, and the `!ask` data agent's `search_loot` tool |
| `bot/autojoinrefund.py` | Auto join refunds: `AutoJoinTracker` (each town's auto joiners, counted from a `players` query and its `AutoJoin.Raid`/`AutoJoin.Dungeon` counters), prices, the `autojoin_refunds` and `autojoin_refund_claims` tables' recording, claims under the 12-hour limit, and the hourly purge. `bot/cogs/autojoin_refund.py` has `!autorefund` and the reward |
| `bot/exchange_log.py` | `bot.exchange` logger: session IDs, saving lines to the database, the 60-day purge |
| `database/` | Tables in `models.py`, helpers in `utils.py`, session in `session.py` |
| `ravenpy/` | RavenNest API client, shared with `ravenhelper-bot` |
| `utils/` | Sandboxie process control (`runshell.py`), finding and closing windows (`windows.py`), routines, alert monitors, helpers (`markdown.py`: escaping and pipe tables for pastes; `atomicfile.py`: `replace_text`, for the files the site reads) |
| `tests/` | `test_ai_help_agents.py`, `test_ai_help_chat_transcript.py`, `test_ai_help_chatlog.py`, `test_ai_help_document.py`, `test_ai_help_invalidation.py`, `test_ai_help_kb.py`, `test_ai_help_memory.py`, `test_ai_help_prometheus.py`, `test_ai_help_resume.py`, `test_ai_help_sandbox.py`, `test_ai_help_session_history.py`, `test_ai_help_streaming.py`, `test_ai_help_subagents.py`, `test_ai_help_transcripts.py`, `test_ai_help_user_prefs.py`, `test_ai_help_wiki.py`, `test_autojoin_refund.py`, `test_channel_bugfixes.py`, `test_chat_bursts.py`, `test_clan_suggest.py`, `test_clients.py`, `test_cold_start.py`, `test_command_bans.py`, `test_command_framework.py`, `test_config.py`, `test_control.py`, `test_event_info.py`, `test_freeze_watch.py`, `test_game_commands.py`, `test_game_logs.py`, `test_gifting.py`, `test_help.py`, `test_helper_actions.py`, `test_helper_characters.py`, `test_helper_commands.py` (the helpers' commands in chat and over HTTP, the scroll queue and restarts in `bot` towns), `test_helper_items.py`, `test_helper_market.py`, `test_helper_registry.py`, `test_helper_reminders.py`, `test_helper_smalltalk.py`, `test_helper_source.py`, `test_helper_text.py`, `test_helper_utils.py`, `test_identity.py`, `test_identity_towns.py`, `test_inspect_wait.py`, `test_item_exchange.py`, `test_item_pictures.py`, `test_item_uses.py`, `test_kick_commands.py`, `test_kick_connection.py`, `test_kick_events.py`, `test_kick_login.py`, `test_kick_rewards.py`, `test_kick_sending.py`, `test_kick_towns.py`, `test_kick_webhook.py`, `test_loot_log.py`, `test_middleman_api.py`, `test_player_feed.py`, `test_player_list.py`, `test_player_delta.py`, `test_player_page.py`, `test_player_series.py`, `test_query_players.py`, `test_quest_exp.py`, `test_ravenbot_fallback.py`, `test_ravenfall_loc.py`, `test_ravenfall_shutdown.py`, `test_ravenfall_updater.py`, `test_ravenpy_login.py`, `test_single_instance.py`, `test_site.py`, `test_site_docs.py`, `test_site_help.py`, `test_site_items.py`, `test_site_history.py`, `test_site_steps.py`, `test_site_push.py`, `test_stock_commands.py`, `test_stock_feed.py`, `test_stop_process.py`, `test_viewer_lookup.py`, `test_stream_quests.py`, `test_town_link.py`, `test_tower_where.py`, `test_tower_vote.py`, `test_town_query.py`, `test_twitch_optional.py`. Helpers: `async_case.py` (`AsyncTestCase`, the base for every async test: `IsolatedAsyncioTestCase` with asyncio debug mode off, which made the suite several times slower; `ASYNC_TEST_DEBUG=1` turns it back on), `ai_help_fakes.py` (scripted LLM client and git helpers), `fake_chat.py` (`ready_chat()` and `chat_manager()`, for a town whose chat the bot is in), `fake_kick.py` (a fake Kick API), `fake_multichat.py` (multichat's answers behind a `MultichatSource`), `fastclock.py` (sped-up time for tests that run real restarts and updates), `live_socket.py` (reading the site's live sockets, answering pings), `shared_loc.py` (one loaded `definitions.yaml`), `helper_case.py` (a `?` and `!` dispatcher pair with a fake RavenNest client for the ported helper cogs) |
| `scripts/` | One-off scripts, run from the repo root with `python -m scripts.<name>` (e.g. `python -m scripts.itemcreditprice`). `import_helpers` imports multichat's helper accounts, `kick_say` sends one test message to a town's Kick chat, `helperdata.py` reads the helpers' data for the stock scripts |

Sibling repos in the parent folder: `ravenfall-middleman` (Go), `ravenfall-multichat`,
`ravenfall-webops`, `watchdog`, `ravenhelper-bot`.

## Docs

- [docs/architecture.md](docs/architecture.md): components, startup, how a message
  travels between Twitch, RavenBot, the middleman, the game and the bot, config.
- [docs/restarts-and-monitoring.md](docs/restarts-and-monitoring.md): RavenBot
  watchdog, restart tasks, monitors, updater, town shutdown.
- [docs/commands-and-credits.md](docs/commands-and-credits.md): command framework,
  cogs, credits, scroll queue.
- [docs/multichat-retirement-plan.md](docs/multichat-retirement-plan.md): the phases of
  replacing ravenfall-multichat, and which are done.

## Rules

- Work on `main` and refactor incrementally. Don't revive the rewrite branches
  (`modularize-compartment` and others). They and the README are stale.
- New work goes in its own session.
- Don't throttle `bot/middleman.py`. RavenBot (LocalBot) sends at most 20 chat
  messages in a 30 second window and throws away the rest without queueing them.
  `bot/ravenbotfallback.py` works around that: it posts from the bot's account
  each game message RavenBot hasn't posted within 1.5 s.
- `ravenpy/` is shared with `ravenhelper-bot`, so don't change it casually.
- Leave the vendored `twitchAPI/` and `utils/routines.py` alone.
- Commit messages are short and lowercase and end with
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Gotchas

- Local `.env` and `config.toml` belong to the rewrite. `main` reads older
  variables (see `.env.example`), and `main.py` needs `channels.json`.
- `get_settings()` is cached after its first call, so `load_dotenv()` must come
  first and nothing should call it at import. A test that changes the environment
  uses `set_env` from `tests/test_channel_bugfixes.py`. `bot/ravenfallupdater.py`
  still reads its own variables with `os.getenv`.
- HTTP calls in `bot/` go through `get_session()` from `bot/clients/session.py`,
  not a new `ClientSession`. It closes each connection after its request and has
  no connection limit, on purpose (see that file).
- The bot runs on several event loops. twitchAPI gives chat and each EventSub
  websocket their own thread and loop, and commands run on those, not the main
  loop. `get_session()` keeps one session per loop for this reason.
- Live towns run on `pc3-server` (`rf_query_url`s, middleman `pc3-server:7101`,
  multichat `pc3-server:7200`), not this PC. Local logs and game files say nothing
  about live behaviour.
- `pc3-server` runs an old middleman build, and moving `main` to the newest one is
  in progress, so `bot/messageprocessor.py` accepts both key styles
  (`correlation_id` and `correlationId`). Keep both until that's finished. The HEAD
  of the middleman repo isn't what's live.
- The game sources are git clones in `C:\Users\borkedcube\sof ware\ravenfall src`: `Ravenfall-Legacy-git`,
  `RavenBot-git` and `RavenNest-git` (upstream `zerratar/*`). Pull the latest changes before reading them.
  `Ravenfall-Legacy-git` must be at the latest release of the game: `git fetch --tags`, then check out the
  newest release tag (like `v0.9.8.2a-alpha`), not `master`, which can be ahead of what towns run.
- `bot/ravenfallchannel.py` is very large and due to be split. Search it rather
  than reading it whole.
- Query towns through `RFChannel.get_query` and its helpers, never with a new
  `QueryClient`: `TownQuery` keeps one request in flight per town. Since v0.9.8.3a
  the game handles one query at a time on its main thread, a query it gave up on
  still runs, and `players` costs rows². Ask for `fresh=True` only when the
  answer must come after the call.
- Middleman "client" means RavenBot and "server" means Ravenfall, except on towns with
  `"ravenbot": "hosted"` (Kick), where the game is the client and the official bot the
  server. Never call `send_to_client`/`send_to_server` directly: use `RFChannel.link`.
- Any town can be without chat: Twitch may be off or not connected (it can come and go at any
  time), and one without `"twitch"` in its `platforms` has one only while `KickConnection.can_chat` says so. `has_chat` is also False for a while after Twitch refuses the bot's messages (`ChatRefusals`). Ask
  `RFChannel.has_chat` each time (`on_twitch` is only the configured platform, for whose ids and
  senders are Twitch's). Without it `send_chat_message` does nothing, so don't block a game message to
  say it in chat instead, and don't make the game wait on something said in chat
  (`run_streamer_command` sends those commands straight to the game). Kick user ids
  must never be recorded as Twitch ids.
- Columns and fields called `twitch_id` hold user ids, which are negative for Kick users without a linked
  Twitch login. Never store or compare a raw Kick id (it can equal somebody's Twitch id), and never send a
  negative id to the game, Twitch or RavenNest. Only RavenNest's `connections` prove a link: never a name, the
  account id in a RavenBot message, or the platform id the game has for a player.
- A new table with a user id must be added to `MOVED_COLUMNS` in `database/identity.py`, or to the kept list in
  `tests/test_identity.py`. Anything kept in memory by user id must `subscribe` to `UserChange`.
- On Kick the official RavenBot is called `@Ravenfall`, and the `@` is part of the name. Never strip it to compare.
- A town can have two chats. Before keeping a message from RavenBot or the game to answer it in chat, ask
  `RFChannel.answers_for_ravenbot(platform)`, not `has_chat`.
- Never post text that starts with `!` or `?` on Kick: the hosted RavenBot runs commands from every account, the bot's too.
- `KICK_BOT_USER_ID` is the id of the app's own `@` account, not of the account that made the app. `kick.log` gives the right one.
- A Kick login isn't a name in the game. Whatever is sent to the game for a chatter goes through `game_player` or
  `named_player` (`bot/chatplayer.py`), never `author_login`.
- Kick commands run on the main loop, so nothing in a command may block it. Only Twitch events have `bot_twitch`,
  `channel_twitch` and `twitch_chat`. Use the `ChatOnly` check, and `TwitchOnly` only for what is Twitch's alone.
- `on_twitch_redeem` handlers run for Kick rewards too. Set `refund_after_crash=True` only if a handler that was cut
  off can't have given anything, give credits in the transaction of `ctx.data.accept_in(session)`, and use `leave_open`
  when nobody can tell whether they got it. A queued scroll paid on Kick is settled only by
  `save_scroll_queue(used=…)` or `(refunded=…)`.
- Kick tokens never go in logs or errors: raise `KickError` `from None`, and save tokens only through
  `bot/kick/store.py`. Never resend a Kick message whose result is `UNKNOWN`: it may have been posted.
- In a town whose `helper_commands` is `bot`, nothing may send multichat a command, nor post one in chat instead
  (`RFChannel.multichat` refuses). A command that may have worked is never sent again: check what the game shows.
- The hosted RavenBot isn't given the game's answers to what the bot sends. Send a command whose answer belongs in
  chat with `RFChannel.command_game` or `send_ravenfall(forward=True)`, which say it, not `link.send_to_game`.
- On hosted towns the game says `session` only right after connecting. Nothing may
  hold it back, and nothing may reconnect the middleman.
- RavenBot lost replies come from its chat limit, not the game (the bot now resends
  game messages, but not RavenBot's own replies). To probe the
  middleman use `player_count`: `ping` doesn't come back through
  `/api/send-and-wait-response`.
- The game message field is spelled `Recipent` on the wire.
- RavenWeave (`RavenWeave.exe`, `updater/`) was removed on purpose. Don't let
  updates install it.
- The live site's links (`rf.borkedcube.moe/s/<thread_id>`) have no login: the random
  12-hex thread id is the secret. Never print thread or session ids anywhere public
  except inside these links. The site page shows the `!aisession` paste's lines plus,
  collapsed, every tool step (its arguments and result load from
  `/s/<thread_id>/step/<file_key>/<line>`) and each subagent's transcript, with anything
  shaped like a session id (12 hex digits) redacted (`web/convo_render.py` `redact`). A
  step link names its file by a hash of the file name, never by session id.
- `!ask` documents (`/d/<doc_id>`) have their own random id and keep no thread,
  session or user id. Widgets run in frames with `sandbox="allow-scripts"` and a
  CSP `sandbox`: never add `allow-same-origin`. Only `!ask` documents, the
  `!help` command list (`/help`), the item reference (`/items`), the live player lists (`/p/<town>`), the `!aisessions`
  and `!aisession` pages (`/h/<id>`, `/s/<thread_id>`) and `!aimemories` (`/m/<id>`) go
  to the site; other pastes (like `!aibanlist` and `!aitrustlist`) stay on `upload_to_bin`.
- The site's CSP has no `'unsafe-inline'` for styles: no `style` attributes in its HTML.
- The `/p/` graphs' state strip reads `session_player:rf_player_place:code` (activity * 1024 +
  island * 32 + training), a recording rule on pc3-server copied from
  `docs/prometheus/player-state-rules.yml`. Its tables are repeated in `web/static/players.js`
  (`STATE_ACTIVITIES`, `STATE_ISLANDS`, `STATE_SKILLS`): change both together, and add new
  activities at the end, since recorded codes keep their numbers (9, pirates, and 10, a tower boss, outweigh a gate). Never read
  `rf_player_info` over time: its `coins` label makes ~100k series a day per town.
- Viewers of `/items` never add reads either: the bot reads every town's stock from the helper source every 45 s while anyone has the page open (`bot/stockfeed.py`), however many there are.
- Viewers of `/p/<town>` must never add game queries: the bot polls a watched town
  at most every 10 s however many viewers it has (`bot/playerfeed.py`).
- The live pages' `<page>/events` are WebSockets, not SSE: behind `cloudflared` a closed tab often
  never closes its connection, so the site pings every 25 s and closes a viewer that hasn't
  answered (`pong`) in 60 s, which frees its slot (12 per IP) and its `/p/` demand. A refusal
  after the upgrade is a close code (4404, 4429) so the page can show it; a bad `Origin` is a 403.
- `/items` viewer lookups are rate-limited per IP on the site (`LOOKUPS_PER_MINUTE`) and go to RavenNest, never the game. The site sends `lookup` lines only to bots on push protocol 4 or later.
- The site sends `event` lines (Kick's) only to bots on push protocol 5 or later, and may send one twice.
- The site sends `demand` lines only to bots on push protocol 2 or later. Older bots
  take any line from the site as the connection closing.
