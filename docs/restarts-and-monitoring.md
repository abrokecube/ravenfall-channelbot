# Restarts and monitoring

Each town runs in a Sandboxie box. `utils/runshell.py` wraps process control
(`stop_process`, `start_process`, `restart_process`). A box can hold several towns,
and RavenBot may be shared by them.

Every stop of the game (restart, update or shutdown) passes `GAME_CLOSE_TIMEOUT` (30 s)
to `stop_process`. A game with a visible window gets one `WM_CLOSE`
(`utils/windows.py`), so it saves its players to RavenNest, ends its session and exits.
It is killed if it's still running after 30 s. It must be asked only once: a second
`WM_CLOSE` during the save makes the game quit without waiting for it, which is why
this isn't `taskkill` without `/f`. A headless game (`-batchmode`) has no window and is
killed at once, and if the box's processes can't be listed, `taskkill /f` runs in the box
as it does for RavenBot. The bot only sees windows on its own desktop session.
The log says which of these happened.

## RavenBot watchdog

The watchdog checks that RavenBot answers monitored commands. It lives in
`bot/ravenfallchannel.py`. Only commands listed in `COMMAND_TIMEOUTS` are watched,
each with its own timeout.

`monitor_ravenfall_command` runs for chat from viewers (`event_twitch_message`) and
for the bot's own messages (`send_chat_message`). Then `monitor_ravenbot_response`
starts `_monitor_ravenbot_response_task`, which does nothing when any of these holds:

- the town uses the hosted RavenBot (`"ravenbot": "hosted"`), which the bot can't restart
- `monitoring_paused` is set
- a check is already running (`is_monitoring`)
- the updater is holding restarts (`holding_restarts`)
- the town is in `town_shutdown.held`
- a restart is in progress (`_restart_in_progress`)

`_await_ravenbot_response` decides what counts as a reply. It keeps waiting while a
dungeon is preparing. With the middleman connected, any message from RavenBot counts
(`ravenbot_waiter`). Without it, only a chat message from `RAVENBOT_USER_ID` counts
(`twitch_message_waiter`), so while the bot isn't in the town's chat (`RFChannel.has_chat`)
the check is skipped. A silence that overlaps a restart, or chat going away, is not a failure.

| Attempt | Action |
| --- | --- |
| 1, 2 | `restart_ravenbot`, then retry the command |
| 3 | `queue_restart(10, reason=UNRESPONSIVE)` for the game |
| After that | Gives up and pings the owner |

The count resets once `RETRY_WINDOW` passes. Commands the bot sent itself set
`resend_text`, so the bot resends them after a restart. Viewers have to resend
their own.

A missed reply can also mean RavenBot hit its chat limit of 20 messages per 30
seconds per channel. The game has nothing to do with that case. The bot posts game
messages RavenBot dropped (see [architecture.md](architecture.md#dropped-ravenbot-messages)),
and that doesn't touch the watchdog, which watches commands going from RavenBot to the game.

`pausemon`, `resumemon` and `togglebotmonitor` all use `monitoring_paused`, but
differently. `pausemon` and `resumemon` stop and start the whole `RFChannel`, while
`togglebotmonitor` only flips the flag and leaves routines running.

## Restart tasks

`RFChannel.queue_restart` creates an `RFRestartTask` from
`bot/ravenfallrestarttask.py`. It refuses and returns nothing in these cases:

- `holding_restarts` is set, except for `GAME_UPDATE`
- `blocks_restart`: an update is available, except for `GAME_UPDATE`, `SHUTDOWN` and
  forced restarts. A restart already counting down is cancelled when one shows up
- the town is in `town_shutdown.held`, except for `SHUTDOWN`
- `monitoring_paused` is set, except for `USER`, `GAME_UPDATE` and `SHUTDOWN`
- a task with the same reason exists and `overwrite_same_reason` is false

`RestartReason` values and what queues them:

| Reason | Source |
| --- | --- |
| `AUTO` | `auto_restart_routine`, on `restart_period` (minimum 20 minutes) |
| `USER` | `rfrestart`, the "Restart Ravenfall" redeem |
| `UNRESPONSIVE` | Watchdog, or `auto_restart_routine` when the session query has failed for 2 minutes (`GAME_SILENCE_RESTART_SECONDS`; the timer resets after each restart and while the town is shut down) |
| `MULTIPLIER_DESYNC` | `mult_check_routine` |
| `ITEM_DESYNC` | `ItemAlertMonitor` |
| `MEMORY_USE` | `RAMUsageAlertMonitor` |
| `GAME_UPDATE` | `RFGameUpdater` |
| `SHUTDOWN` | `RFTownShutdown` |
| `LONG_FREEZES` | `auto_restart_routine`, when the game's loading freezes have grown too long (see [Long loading freezes](#long-loading-freezes)) |
| `NOT_RUNNING` | `auto_restart_routine`, on the first failed session query when the town's Sandboxie box has no `Ravenfall.exe` (`list_box_processes` in `utils/runshell.py`; a listing that fails counts as unknown and leaves the 2-minute wait). This is how towns come back after a reboot, within one check of the bot starting |

### Task lifecycle

`_waiting` counts down, with warnings and the pre-restart step at `WARNING_MSG_TIMES`.
The last entry runs `_ravenfall_pre_restart` at 20 seconds left, which saves training
data and has a random helper leave: `?randleave` through multichat, or `HelperActions.leave_random`
in a town whose `helper_commands` is `bot`. The restart waits 15 seconds at most for the latter, and
goes on if it fails.

`_event_watcher` runs alongside it and pauses the countdown during a dungeon, dungeon
preparation (a v0.9.8.3a gate loading counts) or raid, a tower boss countdown or a tower
boss fight with players in it (v0.9.8.3a, `RFChannel.tower_boss_attempt`), a pirate raid
or treasure hunt on the banana island (v0.9.8.4a, `RFChannel.mangrove_event`, which reads
the `mangrove` table from two minutes before the restart, while paused, or when other
towns wait on this one, waiting 5 s at most), and when the
game server or updater is down. `peers` holds the
other towns' tasks during an update, so one town's event holds them all. `force`
skips all of these checks. Resuming makes sure at least 60 seconds remain while the bot
is in the town's chat (nobody reads the warning otherwise).

A `NOT_RUNNING` task skips the pre-restart step, the event and `peer_busy` checks and
the 60 seconds: a game that isn't running has no players and its events are left over
from before it stopped. It waits for RavenNest and the update check for at most
`NOT_RUNNING_MAX_WAIT` (60 s), long enough for the network to come up after a reboot.

When the countdown ends, `before_stop` runs, then `_execute` calls `_stop_ravenfall`
for a shutdown or `_restart_ravenfall` otherwise. `postpone`, `pause`, `unpause` and
`cancel` are the controls, and `postpone_restart` and `cancel_restart` are their
`RFChannel` wrappers.

### The restart itself

`_restart_ravenfall` holds `channel_restart_lock` and `global_restart_lock` while
stopping and starting the game, retrying until `_launch_ravenfall` succeeds.
`_launch_ravenfall` forgets the town's cached query answers and polls
`select * from session` every 2 s (`LOGIN_POLL_SECONDS`) until it says
`authenticated`. While the channel lock is held, the town's other queries aren't
sent (see `bot/clients/townquery.py`), so that poll is all a starting game gets. Its
`before_start` hook runs after the stop, while the game is down, and holds the channel
lock but not the global one. The updater uses it to install files.

Towns still start one at a time under `global_restart_lock`, after a reboot too.
`_launch_ravenfall` doesn't stop a game its box isn't running. Once the game has
logged in it calls `start_ravenbot_if_down`, which starts RavenBot if the box isn't
running it (one check at a time, under `manager.ravenbot_start_lock`, since towns can
share a box), except on towns with the hosted RavenBot. `auto_restart_routine` also calls it once, on the first answer after the
bot starts.

`_ravenfall_post_restart` waits for players, brings the helper back (`?undorandleave`,
or `HelperActions.undo_leaves`, waiting a minute at most), and calls
`restore_auto_raids` if the middleman is connected and `auto_restore_raids` is on.
`channel_post_restart_lock` covers this step. `restore_leavers`, which puts back whoever is still
out, leaves a town alone while it's held.

`restore_sailors` exists but isn't called from post restart at the moment.

## Monitors

Both are in `bot/ravenfallmanager.py` and extend `BatchAlertMonitor` from
`utils/alert_monitor.py`.

- `ItemAlertMonitor` restarts a town whose item count hasn't grown, for
  `ITEM_DESYNC`.
- `RAMUsageAlertMonitor` reads Prometheus and Sandboxie process lists against
  `MAX_RAVENFALL_MIB` and `MAX_RAVENFALL_TOTAL_MIB`, for `MEMORY_USE`.

### Long loading freezes

The game stops answering while it loads a gate or a tower floor, which in a
v0.9.8.4a boss rush is every minute or two, and those freezes grow the longer the
game runs: 11 to 16 s just after a start, 25 s after 6 to 8 hours, 40 s after a
day. `TownQuery` (`bot/clients/townquery.py`) measures each one, from the first
unanswered request to the answer that ends the run (`recent_freezes`). It misses
freezes shorter than its 10 s request timeout, leaves out those that began or
ended while the town was restarting or shut down, and forgets them all when the
game restarts.

`auto_restart_routine` calls `check_freezes` after each session query. Once the
game has run for 3 h 10 min (`MIN_UPTIME_S` in `bot/freezewatch.py`), it queues a
`LONG_FREEZES` restart with the full 2-minute countdown when the median of the last
5 freezes from the last 15 minutes reaches the town's `freeze_restart_seconds`
(25 by default, 0 turns it off). The median, so one long hitch or a stall of the
whole host doesn't count. It takes over a scheduled restart more than 2 minutes
off, but leaves any other restart alone.

A restart waits for tower bosses, and the bosses of a boss rush don't stop. So
while the restart is pending, the bot ends the rush with `!tower rush stop` in chat
from its own account, after a line saying why. As a moderator's, the game ends the
rush at once (the fight under way is fought out). It says it again a minute later
while the rush runs, 3 times at most, and again if a rush starts anyway (a vote
that passed on its own). If the game counts the stop as a vote (`tower_rush_stop_vote`
or `tower_enter_to_vote` sent to the bot), the bot isn't a moderator there: it logs
an error and stops trying. Meanwhile `refuses_tower_rush` keeps every `!tower rush`
that would start or vote for a rush from the game and tells chat why.

Other routines in `RFChannel`: `dungeon_killswitch_routine` stops dungeons longer
than `MAX_DUNGEON_LENGTH`, and `backup_state_data_routine` backs up `state-data.json`
from the sandboxed folder.

`stream_quest_routine` checks every minute and a second after the game announces
that a quest ended (done, out of time or stopped), skips towns restarting within 2
minutes, and starts a stream quest when none is running. On a v0.9.8.3a game it reads a
running quest from the `streamquest` query table first, and needs nothing more while one
runs. Otherwise it sends `quest_command` through the
middleman to read the offers, which keeps `!quest stream` out of chat. Then
`pick_offer` in `bot/streamquests.py` picks the offer with the highest expected
share of its target. If no offer should reach its target within its time limit, it
picks none and the routine tries again on the next check. Otherwise the routine sends
`!quest stream start <n>` in chat, so the bot account must be a moderator. A start the
game refuses is sent again on the next check. A raid or dungeon offer that only the
game's own timers would move, with no scrolls queued for it and none of either kind
used in the last 15 minutes, is a last resort: it's picked only if no other offer should
finish in time.

While a raid or dungeon quest runs, the routine watches for an answer: a raid or
dungeon scroll used, or progress on the quest. After 15 minutes without one it compares
the quest with the offers it saved that day, because the game doesn't name them while a
quest runs. It compares them against how long the rest of the quest would take on the
game's own timers, and sends `!quest stream stop` if an offer should finish sooner.
On v0.9.8.3a the running quest comes from the `streamquest` query table, which the
game refreshes only from its quest window or a `!quest stream`, so it can keep a quest
the server has already ended. The routine asks `!quest stream` (which refreshes the
table) before a stop, and when the table's quest has 0 minutes left.
Otherwise the quest stays up to its time limit. With no offers saved that day, after a
bot restart for example, the quest stays too. This covers any raid or dungeon quest,
whoever started it. Setting `auto_stream_quests` to false in a town's
`channels.json` entry turns it off, and moderators can toggle it with `!rfquesttoggle`
until the bot restarts. Each check writes what it decided and why to
`logs/streamquests.log`, with every offer's expected share of its target.

The estimate assumes the town keeps doing what it's doing now:

| Offer | Expected progress |
| --- | --- |
| Gathering | Players working that skill, 6 rounds a minute each |
| Kills | Fighters at 10 kills a minute each (`KILLS_PER_MINUTE`), measured from one quest in a high-level town |
| Levels | The town's level gain, measured from two player lists 60 seconds apart |
| Raids, dungeons | Queued scrolls, plus the rest of the stock at the pace raid and dungeon scrolls together were used over the last 15 minutes, plus the game's average spawn timer |
| Items, hero waves | None, so they're never started: they need `!craft`, `!cook` and `!brew`, or the streamer's hero |

## Updater

`RFGameUpdater` in `bot/ravenfallupdater.py` (`rfupdate`, with `--check`, `--force`
and `--cancel`) updates all towns from upstream `zerratar/Ravenfall-Legacy`. The
module docstring has the details. In short:

1. `fetch_latest_release` looks up the release GitHub marks as latest
   (`/releases/latest`, the version derived from the tag) and compares
   `GameRelease.is_newer_than` with `installed_versions`.
2. Towns pre-download `update.7z` to `update/` inside each box, with a `ready.json`
   marker, so `copy_predownloaded_update` tries that before `download_asset`.
3. `extract_archive` needs 7-Zip (`find_seven_zip`, `SEVEN_ZIP_PATH`) because the
   archive uses BCJ2, which py7zr can't read.
4. `holding_restarts` and `holding_scrolls` are set so nothing else interferes.
   `finish_running_restarts` lets running tasks end, and
   `_wait_for_events_to_finish` waits for events.
5. `_queue_restarts` queues one `GAME_UPDATE` restart per town. All towns must go
   down together. `TownGate` holds them in `town_ready` (the `before_stop` hook)
   until all can stop, and in `town_stopped` (the `before_start` hook) until all
   are down and the install has run. The last town to stop runs the install.
6. `install_files` copies files after `wait_for_unlocked_files`. `install_ravenbot`
   updates RavenBot once per box, through `_ravenbot_channels`. Towns on the hosted
   RavenBot aren't in it, and if every town is, RavenBot isn't downloaded and
   `RAVENBOT_FOLDER` isn't needed.

While any town runs an older version than the newest one, no town restarts
(`blocks_restart`), because a game that starts with an update out goes to its update
screen and launches RavenWeave, which isn't there, so the town stays down.
`latest_version` comes from GitHub's latest release (`latest_version_routine` and
`check_update_endpoint`), and `known_versions` holds the last version each town
reported, so offline towns still count. `rfupdate` compares offline towns by their
last version too, and installs without asking when no town has ever reported one.
GitHub's unauthenticated API allows 60 requests per hour per IP, and the routine
polls every 5 minutes (12 an hour, plus one per restart countdown check), so a
token would be needed if the polling is ever sped up.

RavenWeave must not be installed, because the game moves anything in `updater/` into
its own folder on startup. `iter_update_files` skips `updater/`, and `install_files`
deletes `RavenWeave.exe` and `updater/` from the game folder and the box folders.

The fakes in `tests/test_ravenfall_updater.py` run real restart tasks against a
faked game and Sandboxie, so they show the expected order.

## Town shutdown

`RFTownShutdown` in `bot/ravenfallshutdown.py` queues a `SHUTDOWN` task, which stops
instead of restarting. `rfshutdown`, `rfshutdown cancel` and `rfstart` act on the
current town (or `--channel`), and `--all`, `rfstopall` and `rfstartall` act on every
town. A town in
`held` has its watchdog, other restarts and scroll queue blocked, and `active` means
any town is held, which blocks `rfupdate`. `MIN_COUNTDOWN` keeps the countdown longer
than the pre-restart step.

`rfshutdown cancel` calls off a shutdown that hasn't finished and leaves towns already
down alone. A cancelled town keeps running, unless the pre-restart step already sent
its players away, in which case it restarts. `rfstart` does the same, and also starts
towns that are down.

The hold lives only in memory, so restarting the bot brings the towns back.
