# Retiring ravenfall-multichat

The approved plan.

| Phase | State |
| --- | --- |
| 1. Registry, read-only | Built, off by default (`HELPER_REGISTRY_ENABLED`). See [What phase 1 built](#what-phase-1-built) |
| 2. Reads | Built, not yet run live. Off by default (`HELPER_READS=multichat`) |
| 3. Scrolls | Built, not yet run live. Off by default, per town (`helper_commands`) |
| 4. Other commands | Built, not yet run live. Same switch as phase 3 |
| 5. Other projects | Built, not yet run live. Off until they get `CHANNELBOT_URL`, per town in the dashboard (`CHANNELBOT_TOWNS`) |
| 6. Shut down | Not started. See [What's left](#whats-left-for-phase-6) |

With no setting changed the bot works as before. What was built is in
[What phases 2 to 5 built](#what-phases-2-to-5-built), and how to switch over in
[Switching over](#switching-over).

## Background

ravenfall-multichat (sibling folder `../ravenfall-multichat`, `main.py`) is shutting down
completely. It types commands in Twitch chat as the user's helper accounts, and it is also
the bot's only source for which characters are the user's, which town each is in, and their
items, coins and desync. The bot will inject the commands into the game (`RFChannel.link`,
`send_ravenfall`) and keep the registry itself. The bot already has a logged-in RavenNest
client (`global_ctx.ravennest`, `manager.rfapi`), and `ravenpy` is identical in both repos
(don't change it casually). Refactoring to integrate better is welcome. It must work with
Twitch off.

## Whole plan

New modules:

- `bot/helpers/registry.py`: helper accounts and characters (town, items, coins, desync), as
  typed objects, not multichat's `{"status","data"}` dicts. "Stock unknown" is its own error,
  never zero.
- `bot/helpers/refresh.py`: the RavenNest refresh loop and desync calculation.
- `bot/helpers/actions.py` (phases 3 and 4): use scroll, join, leave, relog, sail,
  multiplier. The only place that builds helper senders.
- `bot/cogs/helpers.py`: admin commands.

Phases:

1. **Registry, read-only**: import the accounts, add `!helper add/remove/list`, compare with
   multichat.
2. **Move the reads**: gifting, exchange, stock feed, `!control`, auto-join refunds, `!ask`
   data agent, metrics, restockscrolls/countloyaltypoints, scripts. `!control` refuses if the
   registry isn't loaded.
3. **Move the scrolls** behind a per-town switch, one town first. One `use_scroll()` (used /
   none left / blocked / unknown) for `?rs ?ds ?fs ?ts ?exps` and the scroll queue.
   - Identifiers: `raid_force`, `dungeon_force`, `ferry_boost`, `tower_command` "scroll",
     `use_exp_scroll` with a count.
   - `!ts` has no direct reply on success, only the announcement.
   - After a timeout never resend blindly: check the event or multiplier first.
   - Check that awaited replies still reach `RFChannel.scroll_uses` on the live (old)
     middleman build.
4. **Move the other commands**: `leave`, `join`, relog, `multiplier`, and the commands `?say`
   (through the `!control` translator), `?sailall`, `?raidall`, `?joinall`, `?resync`,
   `?towndesync`, `!helper join <login> [number]`, `!helper leave <login>`.
   - Save characters removed before a restart in the database.
   - Confirm join/leave with a `players` query, since the game can be set not to reply.
   - `TownLink.for_game` strips Twitch ids on Kick towns and the game silently ignores a join
     without a PlatformId, so helper joins need an exception.
   - An unknown platform id makes RavenNest create a new account, and a wrong username can
     rename a character: joins use only verified registry data, never the name-only fallback
     sender.
5. **Other projects**:
   - `borkedstream-server` reads desync, its update time and item counts (add read-only
     `/helpers/towns` to `bot/server.py`).
   - `ravenfall-dashboard` sends `?` text including `?sail <any player> <island>` (add a
     token-protected `/helpers/command`, that sail sent as the streamer).
6. **Shut down**: multichat off but installed for a week, then remove its settings, the
   startup check in `main.py`, its start-up entry on pc3-server and docs; revoke helper Twitch
   tokens last.

Once a town is switched, the bot sends multichat nothing for it, and multichat's own chat
handlers for the moved commands must be off too.

## Phase 1 in detail

Live data from pc3-server: multichat's `channels.json` (Twitch id -> town channel id per
character slot, or null) and `users.json` (Twitch id -> name and flags). Read them, never
modify them, and don't commit them or their contents: the repo gets the import code, not the
account list. What was found in them:

- 55 accounts in `users.json`, 56 in `channels.json`. One id is only in `channels.json`, so it
  has no name: resolve it on RavenNest or report it, don't guess. (The import names it.)
- At least one account has 4 slots instead of 3; multichat only reads characters 1 to 3.
- `users.json` is dated May 31, so names may be old. Take the current name from RavenNest.
- Placements name exactly 4 towns: abrokecube, borkedcube, corpsedcube and dwarfedcube.

To build:

- Tables in `database/models.py` for accounts (Twitch id, login, a "never pick at random"
  flag: multichat's `RANDOM_CHAR_BLACKLIST` is potatbotat and abrokecube) and each
  character's last known town.
- An import script, `python -m scripts.<name> <channels.json> <users.json>`, safe to run
  again, with a dry run. The bot's live `data.db` is on pc3-server, so the user runs it there.
  Test it against a temporary database, not a checkout's `data.db`.
- The refresh loop: two accounts at a time as multichat does, three characters each. Carry
  over the desync calculation with `desync_error_s` / `MAX_DESYNC_ERROR_S`, the trimming and
  the freshness limits. RavenNest failures must keep the last data and its age.
- Town placement: match character ids against each town's `players` rows through
  `RFChannel.get_players(max_age=...)`, never a new `QueryClient` and without adding much load
  (`players` costs rows squared). A character that isn't found keeps its last known town, with
  a separate "in game" flag; otherwise a restarting town would read as zero stock and the
  scroll queue would refund its entries.
- `track_item_use` / `track_coin_use` equivalents. A refresh that began before a gift must not
  overwrite the count after it.
- `!helper add <login or Twitch id>`, `!helper remove`, `!helper list`, admin only. Add checks
  the account on RavenNest, shows its characters, refuses if there are none, and says that
  people who can use `!control` will be able to control it (from phase 2). A login the bot
  hasn't seen needs Twitch connected; an id always works. List links a paste with town,
  training and desync.
- A comparison with multichat (accounts, towns, items, coins, scrolls, desync) that logs
  differences without flooding the log. It doubles RavenNest requests, so make the whole
  registry switchable by a setting, off by default.
- Nothing existing may read from the registry yet, and nothing is sent to the game.
- Tests in the style of `tests/` (`AsyncTestCase`), then the full suite. Update CLAUDE.md's
  tables, `docs/` and `.env.example`.

## What phase 1 built

How it works is in [architecture.md](architecture.md#helper-accounts). For the later phases:

- `manager.helpers` is the `HelperRegistry`, None while the setting is off.
- `registry.town_stock(channel_id)` replaces `get_char_items`, `get_char_coins` and
  `get_scroll_counts`. It raises `StockUnknown`. Check `unread` too: those characters are in
  the town but not in the counts.
- `registry.characters()` replaces `get_char_info`, and `refresh.town_desyncs()`
  `get_desync_info`. `registry.track_item_use(char_id, ...)` and
  `track_coin_use(twitch_id, ...)` take ids, not names.
- Nothing calls the `track_*` methods yet, so until phase 2 a gift shows as a difference from
  multichat until the next read.
- Not carried over: multichat's gear recommendations (`recommendations`), which nothing in
  this bot reads, and characters past the third. RavenNest gives patrons 4 to 6 active
  characters since December 2026.

Differences from multichat on purpose:

- multichat keeps the last desync of a character that stopped training, and reports 0 for a
  town whose samples are all old. The registry has no desync for either.
- multichat adds up coins per character, and an account's characters share theirs. The
  registry counts each account once per town.
- multichat reads only the first stack of a scroll, the registry all of them.

## What phases 2 to 5 built

How it works is in [architecture.md](architecture.md#helper-accounts), the commands in
[commands-and-credits.md](commands-and-credits.md#helper-commands).

- `bot/helpers/source.py`: every read of the helpers' data goes through `manager.helper_source`,
  from multichat or the registry (`HELPER_READS`).
- `bot/helpers/actions.py`: scrolls, joins, leaves, relogs, sailing and `?say`, sent to the
  game as the helper. `helper_leavers` in the database has who has to come back.
- `bot/helpers/commands.py`: the checks and `?` commands, for chat and for HTTP.
- `!rs !ds !fs !ts !exps`, the scroll queue, the resync routines and the restarts go by the
  town's `helper_commands`.
- `GET /helpers/towns` and `POST /helpers/command` in `bot/server.py`.
- multichat's `CHANNELBOT_TOWNS`: towns whose `?` commands it ignores and answers with a 409.
- `ravenfall-dashboard` sends the commands of the towns in its `CHANNELBOT_TOWNS` to the bot, with
  `CHANNELBOT_URL` and `CHANNELBOT_TOKEN`, and the others' to multichat. Each command goes to one of
  them, once, also when it fails. `borkedstream-server` reads `/helpers/towns` with `CHANNELBOT_URL`.

## Switching over

On pc3-server. Do one step, watch it, then do the next. Each program reads its settings when it
starts. The bot stops at once with a message when its settings don't fit together.

1. **Update all four projects** with no setting changed: the bot, multichat, the dashboard and
   borkedstream-server. Everything works as before.
   *Back:* run the old versions. The new table stays unused.
2. **Registry on**: `python -m scripts.import_helpers <channels.json> <users.json> --dry-run`, then
   without `--dry-run`, then `HELPER_REGISTRY_ENABLED=1` and restart the bot. Check `!helper list` and
   `logs/helpers.log` for a day: the differences have to be the [expected ones](#what-phase-1-built).
   *Back:* set it to 0 and restart.
3. **Reads**: `HELPER_READS=registry`, restart. Check `!stock all`, `!scrolls`, `!control list`, one
   gift, and an `!exchange`.
   *Back:* `HELPER_READS=multichat`, restart.
4. **Prepare the dashboard**: a long random `HELPER_COMMAND_TOKEN` for the bot, and for the dashboard
   `CHANNELBOT_URL=http://<bot>:<PRIVATE_SERVER_PORT>` and the same token as `CHANNELBOT_TOKEN`. Restart both.
   Without `CHANNELBOT_TOWNS` all its commands still go to multichat, and it logs that.
   *Back:* unset them.
5. **One town**: pick a quiet one. Set these together, or its helpers get every command twice or never:
   - `"helper_commands": "bot"` for the town in the bot's `channels.json`
   - the town's Twitch id in multichat's `CHANNELBOT_TOWNS`
   - the same id in the dashboard's `CHANNELBOT_TOWNS`

   Stop the bot, restart multichat and the dashboard, start the bot. Then try, in this order: `?towndesync`,
   `?say !multiplier`, `?resync` (the helper has to come back), `!rs`, a queued scroll, `!fs`, `!ts`, a restart
   of the town (a helper leaves before it and comes back after it), and the dashboard's sail button. Watch `logs/helpers.log` and that each
   scroll shows as one use.
   *Back:* undo all three, and restart all three. The bot still puts back helpers it took out.
6. **The other towns**, one at a time, the same way, in all three places. `!exps` uses only the scrolls of the towns on the
   same side, so it can run short until all of them are switched.
   *Back:* as in step 5, for that town.
7. **borkedstream-server**: `CHANNELBOT_URL=http://<bot>:<PRIVATE_SERVER_PORT>`. This works any time
   after step 1. Check its desync and item counts.
   *Back:* unset it.
8. **multichat off**, but installed, for a week. In the dashboard, set `CHANNELBOT_TOWNS=all` (only the
   dashboard knows `all`, multichat wants each town), after which it doesn't need multichat's address. Take that
   (`MULTICHAT_COMMAND_SERVER_HOST`, `MULTICHAT_COMMAND_SERVER_PORT`) out of the bot's `.env` and restart
   it, which only starts without it when nothing uses it. This also ends the comparison.
   *Back:* start multichat, put the address and the dashboard's list of towns back, and go back as far as needed.

## What's left for phase 6

After the week without multichat:

- Delete `MultichatSource`, `bot/helpers/compare.py`, `bot/multichat_command.py`, `multichat_scroll_use`,
  `RFChannel.multichat`, and every branch on `helper_commands`, with their tests.
- Delete the settings `HELPER_READS`, `helper_commands` and multichat's address, `CHANNELBOT_TOWNS` with
  multichat, and the old path in the dashboard and borkedstream-server.
- Take multichat off pc3-server's start-up and out of the docs.
- Revoke the helpers' Twitch tokens last.

## Known limits

- **Kick towns**: the helpers are Twitch accounts. Their joins keep the Twitch id there on purpose, but
  nobody has tried that against a live Kick town.
- **Tower scrolls** have nothing to query. When the announcement doesn't come, the use stays unknown: chat
  is told, and the scroll counts as used until the next read.
- **Refusals that say nothing**: the game says "The tower is not ready yet", "Ferry Scroll can not be used right
  now" and "Unable to use any scrolls at this time" both when it refuses and when it got no answer from
  RavenNest. They count as unknown, so a scroll that was only refused counts as used until the next read.
- **Absent helpers hold the queue** of a `bot` town: while the only helpers with a scroll aren't in the game, the
  queue waits for them and says so once. `!qs refund` gives chatters theirs back.
- **Joins need RavenNest**: a join with a character number that the account no longer has creates a character, so an
  account that wasn't read in the last 2 minutes is read again first. If that fails, nobody joins or relogs.
- **Unread helpers hold the queue**: while a helper in a town hasn't been read since the bot started and the
  others have no scroll, the stock is unknown, so the queue waits instead of refunding.
- **`?sail <player> <island>`** needs the streamer's own character in the game:
  the game takes it only from someone who plays.
- **The game doesn't confirm a sail**. Silence counts as sent.
- **A bot that stops while it uses a queued scroll** keeps the entry and uses another scroll after it starts,
  as before.
- **`!helper leave`** lasts until `!helper join` or `?joinall`, which brings back every helper last seen in the town.
- **Moving a helper** between a `bot` town and a `multichat` town while both exist isn't safe: multichat
  doesn't see it and may move it back.
- **Awaited replies on the old middleman**: whether the live build also passes them on to the bot isn't known. A
  scroll's reply within 5 s of its use isn't counted twice either way.
