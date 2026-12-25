# Architecture

## Components

| Component | Where | Role |
| --- | --- | --- |
| Twitch | `twitchAPI/` (vendored) | Chat over IRC, helix calls, EventSub websocket for redeems |
| RavenBot | Separate process, one per Sandboxie box or town | Reads chat commands and forwards them to the game |
| Ravenfall | Game client, one per town, inside a Sandboxie box | The town. Exposes a local HTTP query API |
| Middleman | `ravenfall-middleman` (Go) | Proxy on the RavenBot to game connection. Sends each message to this bot, which can rewrite or block it |
| Multichat | `ravenfall-multichat` | Separate chat bot: `?` commands, item and coin tracking, desync data, per-town character and scroll data. Being [retired](multichat-retirement-plan.md): the bot can do all of it itself ([helper accounts](#helper-accounts)) |
| WebOps | `ravenfall-webops` | Website actions the API doesn't cover, such as item redemption and loyalty point totals, used through `bot/rf_webops_client.py` |
| Watchdog | `watchdog` | Process watcher used through `bot/process_watchdog_client.py` |
| RavenNest | `ravenpy/` | Game API: login, items, online status |
| This bot | `main.py` | Runs everything above as asyncio tasks in one process |
| Public site | `python -m web` (`web/`) | Live `!ask` conversations at `rf.borkedcube.moe/s/<thread_id>` and each town's live player list at `/p/<town>`, fed by the bot's push channel. See [The public site](#the-public-site) |

In the middleman, "client" is whoever connects to it and "server" whoever it connects
to. Message sources are `client`, `server`, `api-client` (to the server) and
`api-server` (to the client), where `api-*` messages were injected through the
middleman's HTTP API and did not come from either process. Which end is the game
depends on the town's RavenBot, and only `bot/townlink.py` knows:

| `ravenbot` in channels.json | Client | Server |
| --- | --- | --- |
| `local` (default): our RavenBot.exe in the town's box | RavenBot | Ravenfall |
| `hosted`: the official one at ravenbot.ravenfall.stream | Ravenfall | RavenBot |

The rest of the bot uses `RFChannel.link` (`TownLink`): `send_to_game`,
`send_to_game_and_wait`, `send_to_ravenbot` and `origin`.

### Kick towns

Kick towns have `"platforms": ["kick"]` and `"ravenbot": "hosted"`. The two settings are
separate: the first says where the bot can chat, the second who runs RavenBot.

Hosted RavenBot:

- Needs a middleman build with `closeTogether` mappings and
  `/api/send-to-client-and-wait-response`. `middleman_url` points a town at its own
  middleman, so a new build can run beside the old one. Its processor URL is the bot's
  usual one.
- Commands the bot sends don't reach the official bot and neither do their replies. The
  exception is a reply the game sends without a correlation ID, which nothing can match.
- `session`, `ping` and `pong` are never processed, on any town.
- The bot doesn't start, stop, update or watch RavenBot, and doesn't resend its messages:
  the official bot queues what it can't post yet.
- It doesn't reconnect the middleman after a restart. The new game connects by itself.

A town whose chat the bot isn't in: a Kick town while the bot [can't chat on Kick](kick.md#in-a-kick-towns-chat),
or a Twitch town while [Twitch isn't connected](#twitch-connection) or refuses the bot's messages
there. `RFChannel.has_chat` says which, for right now, and `can_chat_on(platform)` for one chat of a
town that has two. It can change at any moment, so ask it each time. Before keeping a message from
RavenBot or the game, ask `answers_for_ravenbot(platform)`.

- The bot neither reads nor writes chat. `send_chat_message` and `send_announcement` only
  log at debug level.
- Announcements the bot otherwise replaces with its own (raids, dungeons, the multiplier,
  item drops and other bursts) go to RavenBot as the game sent them, translated. So do the
  commands the bot answers itself on Twitch (`!inspect`, `!loot`, `!tower close`).
- Commands the bot says in chat (`!town <skill>`, `!dungeon stop`, `!ravebridge end`,
  `!quest stream start`, `!tower rush stop`) go to the game as the streamer
  (`run_streamer_command`). On Kick they always do.
- What RavenBot drops isn't tracked or resent, and item drops posted as announcements
  don't reach the loot log, which reads them from the bursts.

A town without `"twitch"` in its `platforms` (`RFChannel.on_twitch`, which never changes):

- Stored senders are Twitch users, and the game copies a sender's platform onto the
  player, so `TownLink.for_game` takes those ids off. Kick senders seen in RavenBot's
  messages are kept in `platform_senders` and in the database.

## Startup

`main.py` loads `.env`, exits if another copy of the bot is already running on this
machine (`utils/single_instance.py`, a named Windows mutex that covers every checkout
but not other PCs), writes a `pid` file, configures one log file per logger
(`middleman.log`, `rfmsgproc.log`, `rfchannels.log`, `streamquests.log` and so on), and
reads `channels.json` at import. `run()` stops at once if the helper settings
can't work together or multichat's address isn't set while something still uses it
(`check_helper_settings`), then does this in order:

1. `update_schema()` creates missing tables and adds missing columns. It never
   drops or alters anything.
2. Logs in to RavenNest, creates `GlobalContext` and `EventManager`, and adds the
   dispatchers `MyCmdDispatcher` and `TwitchRedeemDispatcher`.
3. Adds the cogs. See [commands-and-credits.md](commands-and-credits.md).
4. Creates `RFChannelManager` and starts it unless
   `DISABLE_RAVENFALL_INTEGRATION` is set.
5. Starts `SomeEndpoints` (`bot/server.py`), which serves `/metrics` from
   `MetricsManager` (`bot/prom_metrics.py`) and the helpers' [endpoints](#helper-endpoints).
6. Starts `TwitchConnection` in the background. Nothing waits for it.
7. Starts `KickConnection` ([kick.md](kick.md)) the same way, with the commands
   (`KickEventSource`) and the towns listening to its chat. It does nothing unless
   `KICK_ENABLED=1`.

`RFChannelManager.start()` loads the known Kick users (`bot/identity.py`), then starts each `RFChannel`, its own routines
(`mult_check_routine`, `resync_routine`, `update_boosts_routine`, and
`restore_leavers_routine` with the helper registry on), and
`MessageProcessor`, but the processor only when `RF_MIDDLEMAN_PROCESSOR_HOST` and
`RF_MIDDLEMAN_PROCESSOR_PORT` are set.

`RFChannel.start()` returns early when `monitoring_paused` is set, which the
`pause_monitoring` config key does at startup. That skips every routine and the
scroll queue load, not only the watchdog.

### Twitch connection

`bot/twitchconnection.py` owns everything of Twitch's: the logins (tokens kept in the
database), chat, and one EventSub websocket per channel for channel point redeems. The
towns run the same whether it works or not.

- `TWITCH_ENABLED=0` in `.env` switches it off: no login, chat, commands or redeems.
- A login Twitch refuses, or one that isn't saved, needs a person. The log has a link to open
  on the bot's machine (the page comes back to port 17563) and the connection waits for it. Only one
  page can be up at a time, so while several accounts need a login each gets 30 minutes in turn.
- Anything else (no answer within 30 s, a user Twitch doesn't return, chat not accepting the
  login) is logged and tried again after 1 minute, then 2, up to 30.
- Chat that stays down for 5 minutes is torn down and the whole connection starts over.
  Shorter breaks are the library's to reconnect.
- Twitch can stay connected and refuse what the bot says: a suspended channel, a ban there
  (`msg_channel_suspended`, `msg_channel_has_consequence`, `msg_banned`), or the bot's account
  itself, which counts for every channel (`msg_user_has_consequence`). Those towns have no chat
  (`RFChannel.has_chat`) for 10 minutes, then the bot tries again. Each time it's still refused the
  wait doubles, up to an hour (`ChatRefusals`).
- Each channel's redeem login is a task of its own, so one that fails leaves the others alone.

While chat isn't connected `global_ctx.bot_twitch`, `global_ctx.twitch_chat` and
`manager.chat` are None, and `channel_twitches` only has the channels whose login worked. Read
them when you need them, don't keep them. Without Twitch, `/items` viewer lookups know the
users in the bot's database, due reminders are held until their chat is back, and a scroll
paid with a channel point redeem stays in the channel's reward queue, with a warning in the log.

## How a message travels

### Twitch chat to the bot

`Chat` calls `on_message` in `bot/twitchconnection.py`, which gathers two handlers
together, so a slow command can't make a town miss the reply it's waiting for:

- `TwitchAPIEventSource.on_message` builds a `TwitchMessageEvent` and hands it to
  `EventManager`, which runs the commands.
- `RFChannelManager.event_twitch_message` passes it to the town's
  `RFChannel.event_twitch_message`, which makes a `TownMessage` of it (`bot/chatmessage.py`, the
  same for Kick). That feeds `twitch_message_waiter`, starts the
  RavenBot watchdog if the text is a monitored command (`monitor_ravenfall_command`),
  and handles the `inspect` command.

RavenBot reads the same chat separately. The bot does not relay chat to it.

### Kick chat to the bot

```
Kick -> webhook on the site (web/kick.py) -> push channel -> KickReceiver
          -> KickEventSource.on_message -> EventManager
          -> RFChannelManager.event_kick_message -> RFChannel.event_kick_message
```

Each message gets a task of its own for each of the two, on the main loop, so a slow command holds
up nothing but itself. See [kick.md](kick.md).

### RavenBot to the game

```
Twitch chat -> RavenBot -> middleman -> Ravenfall
                              |
                              v  websocket
                       MessageProcessor -> RFChannelManager.handle_processor_message
                                               |
                                               v
                                       RFChannel.process_ravenbot_message
                                       RFChannel.process_ravenfall_message
```

`ravenfall-middleman/middleman/proxyconnection.go` (`forwardToProcessor`) wraps each
message with its source, addresses, connection id, correlation id and API flag,
then sends it to `MessageProcessor` and waits for the reply.

`handle_processor_message` finds the town by matching `metadata.connection_id`
against `RFChannel.middleman_connection_id`, which comes from the
`middleman_connection_id` channel config key, so the IDs must differ between
middlemen too. Connection messages (`session`, `ping`, `pong`) are passed on as they
are. For the others it:

1. Feeds non-API messages to `event_ravenbot_message` or `event_ravenfall_message`,
   which wake `ravenbot_waiter` and `ravenfall_waiter`.
2. Calls `process_ravenbot_message` or `process_ravenfall_message`.
3. Replies with `{"message": ...}` to forward the result, or `{"block": True}` when
   the handler returned `None` or `{'block': True}`.

`process_ravenbot_message` (RavenBot to game) records users and senders, tracks
training for `task` and `leave`, blocks `inspect` because the bot handles it, and
swaps the sender on `observe` and `travel`. An `observe` aimed at a name is also
remembered, so the game's `not_playing` reply to it isn't sent to chat: the game
means the target there, but the text speaks to whoever asked.

`process_ravenfall_message` (game to RavenBot) rounds skill bonuses, identifies the
string with `RavenfallLocalization.identify_string`, ends Ravebridge when configured,
blocks certain system-platform keys, records characters, tracks auto raids, records
loot for the loot log (`bot/lootlog.py`), turns the game's loot lists (from
`!control`) into pastes with `utils.utils.upload_to_bin`, hands bursts of similar
messages to `ChatBursts`, and translates text with `translate_string`, splitting long
results across several messages with `send_split_msgs`.

`bot/chatbursts.py` combines messages the game sends once per player at the same
moment: pet eggs (the play streak egg at the day's rollover), achievements, battle
pets, hero titles, ferry arrivals, and item drops with their dungeon or raid victory
line. A burst is held until 0.5 s after its last message (3 s at most) and goes out
from the bot as one line, with player names through `unping`. A line too long for
one message becomes a summary and a Markdown paste. Any other announcement that comes
3 times within 2 s is held from the 3rd on and combined the same way. Item drops
stream in one message per item about 150 ms apart (186 took 25 s on 2026-12-04), so
a drop burst with a victory line waits for the number of drops that line announced
(15 s of quiet or 120 s at most if some never come), one without waits for 3 s of
quiet, and each victory line starts a new burst. The item drop
text has no arguments, so `item_drops` and `item_drop_you_found` in
`definitions.yaml` are regexes, and the drops are parsed back out of the text.

String keys live in `data/definitions.yaml`. Per-town translations are at the
`ravenfall_loc_strings_path` channel config key, and
`data/example_translation_strings.yaml` shows the format.

### Dropped RavenBot messages

The towns' RavenBot (LocalBot) sends chat through TwitchLib with its default
limit: 20 messages in a 30 second window that starts with the first one. Anything
over that is thrown away, not queued. `bot/ravenbotfallback.py` posts those
messages from the bot's account instead:

1. `handle_processor_message` passes every game message headed for RavenBot (from the
   game or injected, not blocked) to `RFChannel.expect_ravenbot_chat`. The
   `RavenBotChatFallback` renders it as RavenBot would, with the same template
   rules, the `@user, ` mention, and parts split at 499 characters. Each part is
   kept as pending.
2. `RFChannel.event_twitch_message` passes each chat message from
   `RAVENBOT_USER_ID` to `seen`. That clears the matching pending part, ignoring
   case, spacing and a leading mention. Long texts also match if their first 40
   characters are the same.
3. `ravenbot_fallback_routine` (every 0.25 s) sends whatever is still pending
   1.5 s later. It threads replies to the correlation ID when that is a Twitch
   message ID, otherwise it adds a mention. Parts older than 60 s are let go, and
   so is plain text starting with a command prefix, which RavenBot would run as a
   command.

When RavenBot posts a message the bot already resent, the bot logs it at info
level, which is the sign the delay is too short. The feature is skipped when
`RAVENBOT_USER_ID` isn't set or equals `BOT_USER_ID`, and each town can turn it
off with `resend_dropped_ravenbot_messages`. RavenBot's own replies (help,
cooldowns) never pass the middleman, so they still use up its limit and still
aren't resent.

### The bot to the game and RavenBot

| Route | Used through |
| --- | --- |
| Chat message on Twitch, read by RavenBot | `RFChannel.send_chat_message`, which also starts the watchdog |
| As a helper, in towns with `"helper_commands": "bot"` | `manager.helper_actions` (`bot/helpers/actions.py`) |
| `?` commands through multichat, in the other towns | `RFChannel.multichat`, which falls back to chat, or `send_multichat_command` |
| Middleman, to the game | `RFChannel.link`: `send_to_game`, `send_to_game_and_wait`, and `send_ravenfall` in `bot/gameio.py` |
| Middleman, to RavenBot | `RFChannel.link.send_to_ravenbot`, `RFChannel.send_message_as_ravenbot` |
| Game HTTP query API | `RFChannel.get_query`, through the town's `TownQuery` (`RFChannel.game_query`, `bot/clients/townquery.py`) and `QueryClient` (`bot/clients/query.py`), for `GET {rf_query_url}/select * from session` and similar. Returns `None` on every failure, and for a query it didn't send. `RFChannel.get_player` picks one player out of the shared `players` list. Tables include `session`, `village`, `multiplier`, `dungeon`, `raid`, `players` |

The middleman routes are defined in `ravenfall-middleman/middleman/main.go` and
described in its `API.md`.

HTTP calls in `bot/` share a session from `get_session()` in
`bot/clients/session.py`, which `main.py` closes at shutdown. There's one per
event loop, because twitchAPI runs chat and each EventSub websocket on its own
thread and loop, and commands run on those loops. Each request still
opens its own connection, because the game's query server hasn't been tested with
reused connections, and there's no connection limit, so the middleman isn't
throttled. `utils/utils.py` (the pastes.dev and borkedbin uploads), `utils/websocket_client.py`
and `ravenpy/` keep their own sessions. `upload_to_bin` falls back to rentry.co (on the
shared session), then to pastes.dev, when the configured pastebin fails.

## Town state

`update_events_routine` polls the `dungeon` and `raid` queries every 2 seconds and
sets `event`, `sub_event` and `event_text`. `RFChannelEvent` and `RFChannelSubEvent`
in `bot/models.py` are the values. The restart task and the scroll queue both act on
them. On a v0.9.8.3a game (its dungeon row has `isgate`, which sets
`has_new_query_tables`) it also reads the `tower` table into `RFChannel.tower`. A
tower boss countdown or fight holds a restart (`tower_boss_attempt`), and `!event`
adds the climb and Ravebridge (`get_extra_event_texts`) after the gate or break.
Older games answer the new tables with an error, so they aren't asked.

v0.9.8.4a adds the one-row `mangrove` table: the banana island's pile, a pirate raid
(`pirates.*`) and a treasure hunt (`treasure.*`). The bot asks for it only when the
town's `session` row reports v0.9.8.4 or newer (`RFChannel.game_version`,
`has_mangrove_table`), and the routines don't poll it: `!event` reads it for the raid and hunt
(`eventinfo.mangrove_texts`), a restart's countdown reads it to hold off while
either is on (`mangrove_event`), and `PlayerFeed` reads it (an answer up to 10 s old
will do) for the `/p/<town>` header's banana island lines while someone watches the town.

Never query the `meters` table: reading it freezes the game. The `!ask` data
agent's table allowlist leaves it out.

v0.9.8 gates (dungeons) and breaks (raids) were not described by those queries
before v0.9.8.3a: their boss columns read 0, and there were no columns for a
gate's rank, goal or wave or a break's stage or island. `process_ravenfall_message`
passes the game's own announcements (`dungeon_spawned`, `gate_*`, `raid_start`,
`break_*`) to `RFChannel.event_info` (`bot/eventinfo.py`), which keeps the
current gate and break, and the `GATE:` and `BREAK:` event text and notifications
are built from it and the query rows. From v0.9.8.3a the boss columns hold the
guardian and the rows have `isgate`, `inbossfight`, `progress`, `isbreak` and
`break.*`: those decide whether it's a gate or a break and when a gate's guardian
fight (`DUNGEON_BOSS`) begins, and the text adds the guardian's health. A gate
whose place is still loading (`gate.phase` is `Loading`) has no enemies yet, and
is `DUNGEON_PREPARE`, so the scroll queue and restarts wait for it. The game's
`progress` line and its `gate.redsecondsleft` and `gate.racesecondsleft` clocks
take the place of the bot's own counting when they're there. On older
games a gate's `DUNGEON_BOSS` comes from its guardian announcement, since nothing
is alive between waves either. Without the announcements (the bot restarted
during the event) the text uses the query alone.

Since v0.9.8.3a the game runs each query on its main thread and gives up after
5 s, answering with an error string; `QueryClient` counts any string reply as a
failure. A query the game gave up on still runs later, its listener takes one
request at a time, and each query reads its table once per row (`players` costs
rows²). So every query to a town goes through its `TownQuery`
(`bot/clients/townquery.py`), which:

- sends one request to the town at a time, essential ones (health, login and
  version checks) first;
- shares a request between callers asking the same query, and keeps each answer
  for a few seconds (`TABLE_MAX_AGE`: 1.5 s for `dungeon` and `raid`, 10 s for
  `players`, 30 s for `village`). `get_query(..., fresh=True)`, `newer_than=` or
  `max_age=` ask for a newer one;
- waits 10 s for an answer, longer than the game's 5 s;
- after an unanswered query (timeout, refused connection or the game's
  `TimeoutException`), holds back all but essential queries for 2 s, doubling up
  to 30 s;
- sends only essential queries while `channel_restart_lock` is held or the town
  is shut down, so the login wait is the only thing asking a starting game;
- runs on the main loop: calls from other loops are handed to it;
- never queries `meters`, which freezes the game.

Other programs that query the same towns (borkedstream-server's dashboard polls
`dungeon` and `raid` every 0.5 s, and every 0.1 s during events) add to this, and
the bot can't pace them.

`update_middleman_connection_status_routine` keeps the town's middleman connection
state current. `RFChannelManager` tracks whether the processor has any connection
(`middleman_connected`) and whether the middleman is in power saving
(`middleman_power_saving`).

## The public site

`python -m web` is its own process on the same computer as the bot, so public
traffic never reaches the bot's event loop. It binds only to 127.0.0.1 (`SITE_PORT`,
default 7300) and is published at https://rf.borkedcube.moe/ through a Cloudflare
Tunnel; per-IP limits use `CF-Connecting-IP`. Like the bot, it takes a single-instance
lock (`ravenfall-site`) and writes its pid to `site.pid` for the watchdog.

- **Push channel.** `bot/sitepush.py` connects to the site's listener on
  127.0.0.1:`SITE_PUSH_PORT` (default 7301) and sends JSON lines: an auth line with
  `SITE_PUSH_TOKEN`, every snapshot it holds, `synced`, then snapshots as they change
  and a ping when idle. A snapshot is the whole state of one (topic, key), so the site
  keeps the latest per key and a reconnect just resends them. `publish()` never blocks,
  works from any thread or loop, coalesces per key and drops when its queue is full.
  It also drops (and logs) any snapshot over 8 MiB (`MAX_SNAPSHOT_BYTES`): the site
  reads lines up to 16 MiB (`MAX_LINE_BYTES`), and an unreadable snapshot would be
  resent and break the connection on every reconnect. The site logs a line over its
  limit before dropping the connection.
  The first topic is `ai.jobs` (`AiHelpService.live_payload()`: open `!ask` turns,
  queued and running research and audit jobs, and the threads a follow-up can still
  resume with when their window closes, checked for changes every second). When
  the bot isn't connected the site shows the live state as unknown, not stale.
  Since protocol 2 the site sends one kind of line back: `demand`, the keys of a topic
  its viewers are watching, on every change and to each new connection. The bot forgets
  all demand when the connection drops. The site sends demand only to a bot whose auth
  line says `v` 2 or later, since a protocol 1 bot takes any line as the site closing.
  Protocol 5 adds `event` lines: something the site received for the bot, so far
  [Kick's webhooks](kick.md). They go only to a bot on `v` 5 or later that sent
  `{"type": "events", "on": true}`, which it does once something handles them
  (`sitepush.set_event_handler`). The bot answers `event.ack` when it's done with one. Until
  then the site keeps it (`EventBuffer` in `web/push.py`, at most 500 chat messages and 1000
  others, in memory) and sends it again to the next connection, so the bot can get one twice.
- **Kick's webhook.** With `KICK_ENABLED=1`, `POST /kick/webhook` (`web/kick.py`) takes Kick's
  events; otherwise it's a 404. It's the only path that takes a POST, and it's outside the pages'
  per-IP limit. A request must have sensible headers and at most 64 KiB, and Kick's RSA signature
  over them. An address that sends 30 bad requests in a minute is turned away unread. Kick's public
  key is fetched when it's first needed, and again when a signature doesn't fit, at most once a
  minute. Repeats and chat older than 60 s are answered with a 200 and dropped: Kick ends
  a subscription after a day of failures.
- **Transcripts.** The site reads the `!ask` transcripts (`AI_HELP_TRANSCRIPTS_DIR`)
  from disk. `web/index.py` maps thread id → files across every day folder, re-listing
  only folders whose time changed, every 2 s. `GET /s/<thread_id>` renders the same
  lines as the `!aisession` paste (`build_conversations`) as HTML (`web/convo_render.py`).
  Each run of tool calls opens to its steps, and each subagent (`research`, `audit`,
  `data`, and their own subagents, which `web/index.py` puts in the same thread) to
  what it was asked, its steps and its answer, under the `delegate_task` call that
  started it. A step's arguments and result load when it's opened, from
  `GET /s/<thread_id>/step/<file_key>/<line>`: `file_key` is a hash of the transcript's
  file name and `line` the record's line in it; only `tool_call`, `tool_start`,
  `subagent_complete` and `chat_writer` records of that thread's own files are served.
  When the chat writer ran, its step is a line of its own (`writer`) between the last
  run and the reply, opening to its model, sizes, the brief it was handed and, when it
  fell back (shown as failed), why; the `!aisession` paste leaves it out. Anything shaped
  like a session id is redacted from steps and subagent text. Only ids matching `^[0-9a-f]{12}$` that are in the
  index (or queued in `ai.jobs`) get a page; anything else is a 404 that says
  conversations are kept `AI_HELP_TRANSCRIPT_RETENTION_DAYS` days.
- **Live updates.** `GET /s/<thread_id>/events` is a WebSocket (`web/livesocket.py`,
  `static/socket.js`), as are the `/h/` and `/p/` pages' `events`. One
  watcher per followed conversation, however many viewers, stats its files every
  second and sends the changed lines, the heading and the queue status. Each message
  is a JSON text frame, `{"type": ..., "data": ...}`. The site sends `{"type": "ping"}`
  every 25 s and the page answers `pong`; a viewer silent for 60 s is closed. Behind
  `cloudflared` a closed tab often never closes its connection to the site, and with
  one-way SSE those dead streams piled up until the per-IP cap (then 4) refused every
  new page; now they're reaped within a minute, and the cap is 12 per IP. The pings are
  messages rather than protocol pings so they cross the tunnel end to end and keep
  Cloudflare's idle timeout from closing a quiet page, and the site sends them because
  a background tab's timers are throttled. A refused upgrade (unknown page, too many
  connections) is accepted and closed with 4000 plus the status (4404, 4429) so the page
  can say why and stop; 4000 itself asks the page to reconnect at once for a fresh
  state (it fell behind). An upgrade whose `Origin` isn't the site's is a 403, and a
  plain `GET` a 426. Pages reconnect with exponential backoff and jitter, up to 30 s,
  until `done`, `gone` or a refusal. A finished conversation stays followed while the bot can still
  resume it (`AI_HELP_FOLLOWUP_WINDOW_SECONDS` after its latest reply): a follow-up's
  turn is a new file of the same thread, so it streams into the same page and the
  same link. The socket closes once that window is over and no job for it is queued.
  (A question the router sends to a new session gets its own link.) Viewers never
  cause bot work or game queries.
- **Links.** With `SITE_PUBLIC_URL` set, the first message after a code check starts
  ends with ` • Live: https://rf.borkedcube.moe/s/<thread_id>` (`sessions_hint()`), and
  `!aisessions` and `!aisession` link conversations, running or finished. Without it the
  old "Follow it with !aisessions" hint and the BorkedBin pastes are used. The random
  thread id is what keeps a link private, so thread and session ids appear in public
  only inside these links.
- **Conversation lists.** `!aisessions` saves its filter (user or everyone, start time,
  search) under a random 16-hex id as `<docs>/history/<id>.json`
  (`bot/ai_help/history_pages.py`; the same filter within an hour gets the same id) and
  replies with `https://rf.borkedcube.moe/h/<id>`. `web/history.py` renders the matching
  conversations as cards (`web/convo_render.py`, the same lines as `/s/`), grouped by
  day, at most 300. For a day after the command, `GET /h/<id>/events` (a WebSocket) streams changes:
  one `HistoryWatcher` per filter sends the cards that changed and the order of all of
  them, so new conversations appear at the top. Filters are deleted after 7 days.
  `static/conv.js` shows times in the viewer's time zone, regroups the days by them, and
  adds the user, channel and text filters and the "hide bot steps" toggle.
- **Memories.** `MemoryPages` (`bot/ai_help/memory_pages.py`) writes each scope's
  memories (a channel's, or the global ones) as `<docs>/memories/<id>.json` whenever
  `MemoryStore` changes them (`on_change`, debounced). The id map, `ids.json`, is never
  served. `!aimemories` replies with `https://rf.borkedcube.moe/m/<id>`; `web/memories.py` reads
  the file on each request, so the page is current on reload and stays up while the bot
  is down. Expired memories are left out.
- **Static files** are cached for an hour, so `web/pages.py` adds each file's
  modification time to its link (`?v=`) and a deploy takes effect on the next load.
- **Command list.** With `SITE_PUBLIC_URL` set, `!help` links `https://rf.borkedcube.moe/help`
  (`/help/all` with `-a`) instead of uploading a paste, and `!help <command>` ends with
  that command's anchor (`/help#stock`) when the reply has room. `HelpCog.publish_site_help()`
  builds the list from every registered command, once after the cogs load and again on
  each `!help`, and saves it as `help.json` in the documents folder (`site_help_path`,
  `bot/helppage.py`) when it changed. It's a file, not a push topic, so the page stays up
  while the bot is down. Commands a plain Twitch viewer's `!help` wouldn't list are marked
  restricted: `/help` leaves them out and `/help/all` badges them with their checks.
  `web/help_render.py` renders it: a sidebar of every command by category (a fixed
  column on wide screens, a `[commands]` drawer on narrow ones), a guide per category
  and a card per command. `static/help.js` adds the sidebar's filter box and marks the
  command in view. Until the bot first saves the list, `/help`
  answers 503. Without the site, or when saving fails, `!help` uploads the paste as before.
- **Player lists.** With the site on, `!playerlist` links `https://rf.borkedcube.moe/p/<town>`,
  with its sort, grouping, columns and name filter in the query string, instead of
  querying the game and uploading a paste (`--paste` still uploads one). The bot
  publishes its towns on `players.towns`, with where each streams (the homepage's
  Twitch and Kick links). `web/players.py`'s `PlayerHub` counts each
  town's viewers (`GET /p/<town>/events`, a WebSocket) and sends the watched
  towns as `players` demand. `bot/playerfeed.py`'s `PlayerFeed` polls each demanded
  town every 10 s, stopping 30 s after its last viewer leaves, never two polls of a
  town at once. It hears demand change (`sitepush.add_demand_listener`), so a town
  someone just opened, or a range someone just picked, is polled at once rather than
  on the next 1 s tick. Each poll runs `!playerlist`'s queries through `TownQuery`
  (a `players` answer up to 7 s old is shared with other callers, and `idle_points`
  takes one up to 12 s old), builds `playerlist.build_player_payload` and publishes it
  on `players` (key: the town). So however many people watch, a town gets at most one
  `players` query per 10 s. Only `players` decides whether a town answers: the
  multiplier and tower come from what the town's routines last read when they have
  it, the multiplier and village fall back to the town's last answer, and the live
  graphs come from Prometheus (on a keep-alive session, `get_keepalive_session()`) in
  parallel with the `players` query, using the last poll's players, within 8 s,
  falling back to the graph caches. A slow Prometheus never marks a town offline. The
  payload has the paste's own cell text, a sort key per column (`sort_keys`) and each
  group's order, so the page sorts and groups exactly like the paste. Each row also
  carries the last 10 minutes of its exp rate, DPS and HPS (`series`, as a unix time and
  a value since payload version 2; DPS and HPS are Prometheus's `rf_player_damage_per_second` and
  `rf_player_healing_per_second`, fetched only when the town's game has them, and []
  when they stay at 0), which
  `players.js` draws as SVG graphs in the XP RATE GRAPH, DPS GRAPH and HPS GRAPH columns. Unlike
  the paste, whose DPS column shows healing when it's higher, the page has separate DPS
  (damage only) and HPS columns, each shown by default when anyone has it. Clan and
  the DPS and HPS graphs are hidden by default, though the paste shows clan; the cells
  keep the paste's braille for the no-JavaScript page. The page's
  Graphs setting picks a longer range (30 minutes to 24 hours, `?range=`): the page
  sends `{"type": "range", "range": <seconds>}` on its open socket (and connects with
  `?range=<seconds>`), `PlayerHub.set_range` moves the viewer and queues that range's
  whole history if it has it (in the viewer's queue, so no `history_delta` can
  overtake it), without the payload again, the hub demands `<town>@<seconds>` on
  `players.history`, and `PlayerFeed` fetches that range from Prometheus only (with the
  characters of the town's last poll, about 150 points per player, each the average
  over its step) as soon as the town's first poll has its players and then every
  `playerlist.history_refresh` (1 to 5 minutes) while it's demanded, publishing
  `build_history_payload`. A history older than 2 minutes (or two steps) goes out
  marked `stale: true`, and the page shows it as loading until the next one. Until
  the history arrives the graphs show the payload's 10 minutes, and a history graph
  always has the payload's newer live points stitched on its end. Every graph, live or history, comes from a
  `playerseries.SeriesCache` per town, metric and range: its points sit on multiples of
  the step, and each refresh asks Prometheus only for the steps since the last one (two
  steps of overlap), and for the whole range only for players it hasn't fetched yet.
  EXP comes from the recording rule `session_player:rf_player_stat_experience:rate30s`
  (in pc3-server's `rules/ravenfall.yml`, one series per player) once Prometheus has it
  far enough back for the query, checked every 10 minutes, and otherwise from
  `rf_player_stat_experience_total`, which has a series per skill and costs about 17
  times as much. The site (`web/playerdelta.py`) sends a viewer the whole payload and
  history first, numbered (`seq`), and then `delta` and `history_delta` events naming
  the number they follow (`base`), with only the graphs that changed, each as
  `[cut, points]` (drop the points from `cut` on, add these). Points
  before the window (`floor(at)` minus the range and the bot's slack) are aged out on
  both sides, and the bot's graph caches keep a margin past it so no point in the
  window drops out between updates. Today's page connects with `?proto=3` and gets
  the slim format: the payload without the braille cells and the sort keys it can
  work out, all-zero DPS and HPS graphs left out, graphs on a regular grid packed as
  `{t, s, v}`, and deltas with only the rows and fields that changed (big fields that
  didn't change named in `same`, `order` when players came, went or moved). Older
  pages (no `proto`) keep the legacy format. The page embeds the slim payload and
  its `seq` in `#pl-data` and connects with `?seq=<seq>`: a page that has the latest
  isn't sent it again, and one a payload behind gets only the delta. Each message
  for many viewers is encoded once per format. `status` goes out on connect and only
  when it changes. A viewer that gets a delta not following its
  number reconnects and starts again from a whole payload. While the town
  restarts, is shut down or doesn't answer, the last table goes out again marked
  `offline` with the reason. The page is rendered without JavaScript (default columns,
  braille graphs, by name). `static/players.js` adds sorting (shift-click for more keys), filters,
  grouping, a column menu, a graph range, and pins, which live only in the
  viewer's `localStorage`. It updates the table's cells and graphs in place. While
  the mouse is over the table it only holds back moving rows (for up to 30 s), not
  their values or graphs. It closes the socket after a tab has been hidden for 60 s,
  and `static/socket.js` reconnects a socket that has heard nothing for 45 s (the
  site pings every 25 s). Cells never wrap: the table
  scrolls sideways in its own box. Unknown towns are a 404 once the bot has said which
  towns it runs.

## Global routines

| Routine | Every | Does |
| --- | --- | --- |
| `mult_check_routine` | 45 s | Checks RavenNest online status and the global multiplier, restarts on `MULTIPLIER_DESYNC` |
| `resync_routine` | 60 s | Has a helper relog (`RFChannel.relog_helper`) in a town with 30 s or more of desync |
| `restore_leavers_routine` | 60 s | Puts back helpers the bot took out of a town that haven't come back |
| `update_boosts_routine` | 3 h | Refreshes boosts |

## Helper accounts

`bot/helpers/` replaces multichat ([the plan](multichat-retirement-plan.md)): it knows the owner's
helper accounts and has them act in the game. Three settings switch it on, and with none of them
everything goes through multichat:

| Setting | Does |
| --- | --- |
| `HELPER_REGISTRY_ENABLED=1` | Keeps the registry up to date (`manager.helpers`), adds `!helper`, and makes `manager.helper_actions`. Both are None while it's off |
| `HELPER_READS=registry` | Everything that reads the helpers' characters, items, coins, scrolls or desync asks the registry instead of multichat |
| `"helper_commands": "bot"`, for a town in `channels.json` | The bot commands the town's helpers and sends multichat nothing for it. Needs both of the others |

Once every town is on `bot`, multichat's address can be left out.

| Module | Does |
| --- | --- |
| `registry.py` | `HelperRegistry`: the accounts, each character's last known town (both saved), and its items, coins, training and desync (in memory) |
| `refresh.py` | `HelperRefresher`: reads every account from RavenNest, two at a time and characters 1 to 3, with 5 s between rounds. Once a minute it looks for the characters in each town's `players` rows (an answer up to 2 minutes old will do). Also the desync calculation |
| `source.py` | `manager.helper_source`, a `MultichatSource` or `RegistrySource`. Every read of the helpers' data goes through it. What isn't known raises `StockUnknown` or is left out |
| `actions.py` | `HelperActions`: use a scroll, join, leave, relog, sail, auto raid, say a command |
| `commands.py` | The `?` commands and the scroll commands' checks, shared by chat and `POST /helpers/command` |
| `compare.py` | `MultichatComparison`: every 5 minutes, compares accounts, towns, items, coins, scrolls and desync with multichat |

- A read that fails changes nothing, and each character has the time it was last read. After
  three pairs of accounts in a row fail, the round stops and the next one starts a minute later.
- A character no game shows keeps its town, and `in_game` turns False (None when a town
  didn't answer). So a restarting town still has its stock.
- `town_stock` raises `StockUnknown` when the stock can't be told, and never says 0 for that.
  When only some of a town's helpers couldn't be read, `!stock`, `!exchange` and `/items`
  (`partial` in the `stock` payload) say that not all is counted yet.
- `track_item_use` and `track_coin_use` take off what was just sent. A read that began before
  that leaves those counts alone.
- A character RavenNest leaves out of three full reads in a row is dropped: it was deleted or
  put in storage.
- `logs/helpers.log` has the differences from multichat, each logged once when two comparisons
  in a row have it and once when it's gone, plus a summary every hour. `!helper list` has the
  current ones.
- `python -m scripts.import_helpers <channels.json> <users.json>` imports multichat's accounts,
  with `--dry-run` to only see what it would do. The bot loads the accounts when it starts.
- `HelperActions` never sends a command again that may have worked. After a timeout it looks at
  the game's raid, dungeon, ferry or multiplier. When they don't settle it, a scroll is
  `UNKNOWN` and counts as used until the next read.
- A helper that leaves for a relog or a restart is saved in `helper_leavers` first and stays
  there until the game shows it again. `restore_leavers` retries, also after the bot restarts,
  but not in a town whose post-restart step is running, which brings them back itself.
- Joins use only what was read from RavenNest: an unknown id makes a new account there, a
  wrong name renames the character, and a number the account doesn't have makes a new character.
  So an account that wasn't read in the last 2 minutes is read again before its join. If that
  fails nothing is sent, and `restore_leavers` doesn't count it as one of its tries.
- The registry can be minutes behind on who is in the game, so before `HelperActions` says that
  nobody with a scroll is there, it looks at a fresh `players` answer.

### Helper endpoints

On the private server (`PRIVATE_SERVER_HOST`, `PRIVATE_SERVER_PORT`), which runs on the main loop:

- `GET /helpers/towns`, without a login: `{"towns": {"<channel id>": {"desync_s": 1.5, "item_count": 123}},
  "last_updated": 1766000000.0}`. What isn't known is null. `last_updated` is the desync's. It names no account.
- `POST /helpers/command` with `Authorization: Bearer <HELPER_COMMAND_TOKEN>` and
  `{"channel_id": "...", "text": "?sailall"}` answers `{"ok": true, "message": "..."}`. Without a token set it
  is always a 403, a wrong one is a 401, a bad body a 400 and an unknown town a 404. A town still on multichat
  is `ok: false`, and nothing is done. After 95 s it answers that it's still working; the
  command goes on, and `logs/httpserver.log` has how it ended.
- The texts are the `?` commands in `bot/helpers/commands.py`, one line at a time. `?sail <player> <island>`
  works for any player: it goes out as the streamer, whose own character has to be in the game. The game
  answers only when it refuses, so 5 s of silence counts as sent.

## Database

`database/models.py` has `User`, `Channel`, `Character`, `AutoRaidStatus`,
`SenderData`, `TwitchAuth`, `UserCredits`, `UserCreditIdleEarn`,
`UserCreditTransaction`, `ChatMessage`, `HelperAccount`, `HelperCharacter` and more. The engine is in `database/db.py`, and
`get_async_session` in `database/session.py` commits on exit and rolls back on error.

To add a column, add it to the model. `update_schema()` adds it to existing
databases. Changing or removing a column needs a manual migration.

## Configuration

Secrets and hosts come from environment variables, all listed in `.env.example`.
`main` reads the older names, not those in the local `.env` and `config.toml`.
`get_settings()` in `bot/config.py` reads them into one `Settings` object on its
first call and keeps it. Nothing reads them at import, except that `main.py` calls
it after `load_dotenv()`. `bot/ravenfallupdater.py` still reads its own.

Towns are defined in `channels.json`, ignored by git. `ChannelConfig` in
`bot/config.py` is its schema, with each key's default. Keys it doesn't know are
ignored. The `command_prefix` key is unused: the prefix is the global
`BOT_COMMAND_PREFIX`.
